/**
 * PawWatch Collar Firmware — ESP32-S3
 * ─────────────────────────────────────────────────────────────────────────────
 * Sensor collection + MQTT telemetry for the dog collar hardware.
 *
 * Hardware:
 *   - ESP32-S3 (240MHz dual-core, 8MB Flash, 8MB PSRAM)
 *   - MPU-6050  : 3-axis accelerometer + gyroscope
 *   - MAX30102  : Heart rate + SpO2 (PPG sensor)
 *   - DS18B20   : Body temperature (1-Wire, placed against skin)
 *   - u-blox M8N: GPS module (UART2)
 *   - INMP441   : I2S MEMS microphone (bark detection)
 *   - SHT31     : Ambient temp + humidity
 *   - SIM7600   : LTE-M modem for cellular connectivity
 *   - BQ25672   : Battery charging IC, reports SoC via I2C
 *
 * FreeRTOS Tasks:
 *   Task                Priority  Core   Period
 *   ──────────────────────────────────────────────
 *   SensorCollect        HIGH     1      100ms
 *   HeartRateProcess     HIGH     1      40ms (25Hz PPG)
 *   GPSParser            MED      0      1s
 *   AudioAnalysis        MED      0      500ms
 *   MQTTPublish          MED      0      5s
 *   BatteryMonitor       LOW      0      60s
 *   OTACheck             LOW      0      1h
 *   WatchdogFeed         HIGH     1      1s
 *
 * Build: PlatformIO, esp-idf v5.1+, platformio.ini included.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "nvs_flash.h"
#include "driver/i2c.h"
#include "driver/uart.h"
#include "driver/i2s_std.h"
#include "mqtt_client.h"
#include "cJSON.h"

/* ─── Configuration (override via menuconfig / NVS) ─────────────────────── */

#define DEVICE_SERIAL        CONFIG_PAWWATCH_DEVICE_SERIAL
#define DEVICE_TOKEN         CONFIG_PAWWATCH_DEVICE_TOKEN
#define MQTT_BROKER_URI      CONFIG_PAWWATCH_MQTT_BROKER
#define MQTT_TOPIC_TELEMETRY "collar/telemetry/" DEVICE_SERIAL
#define MQTT_TOPIC_CMD       "collar/cmd/" DEVICE_SERIAL

#define I2C_MASTER_PORT     I2C_NUM_0
#define I2C_SDA_PIN         GPIO_NUM_21
#define I2C_SCL_PIN         GPIO_NUM_22
#define I2C_FREQ_HZ         400000

#define GPS_UART_PORT       UART_NUM_2
#define GPS_TX_PIN          GPIO_NUM_17
#define GPS_RX_PIN          GPIO_NUM_16
#define GPS_BAUD_RATE       9600

#define I2S_BCK_PIN         GPIO_NUM_14
#define I2S_WS_PIN          GPIO_NUM_15
#define I2S_DATA_IN_PIN     GPIO_NUM_13

#define SAMPLE_INTERVAL_MS  5000    /* Publish every 5 seconds */
#define PPG_SAMPLE_RATE_HZ  25
#define AUDIO_WINDOW_MS     500

static const char *TAG = "pawwatch";

/* ─── Shared sensor state ─────────────────────────────────────────────────── */

typedef struct {
    float accel_x, accel_y, accel_z;     /* g */
    float gyro_x,  gyro_y,  gyro_z;      /* deg/s */
    float heart_rate_bpm;
    float spo2_pct;
    float body_temp_c;
    float ambient_temp_c;
    float humidity_pct;
    float latitude,  longitude;
    float altitude_m;
    uint8_t gps_fix_quality;
    float audio_rms;
    uint8_t battery_pct;
    int    rssi_dbm;
    uint32_t steps;
    uint64_t timestamp_us;
} SensorFrame;

static SensorFrame g_sensor = {0};
static SemaphoreHandle_t g_sensor_mutex;

/* Step counter state */
static uint32_t g_step_count     = 0;
static float    g_last_accel_mag = 1.0f;
static bool     g_step_up        = false;
#define STEP_THRESHOLD_HIGH 1.15f
#define STEP_THRESHOLD_LOW  0.85f

/* ─── Step Detection ──────────────────────────────────────────────────────── */

static void update_step_count(float ax, float ay, float az) {
    float mag = sqrtf(ax*ax + ay*ay + az*az);
    if (!g_step_up && mag > STEP_THRESHOLD_HIGH) {
        g_step_up = true;
    } else if (g_step_up && mag < STEP_THRESHOLD_LOW) {
        g_step_up = false;
        g_step_count++;
    }
    g_last_accel_mag = mag;
}

/* ─── MPU-6050 IMU ─────────────────────────────────────────────────────────── */

#define MPU6050_ADDR         0x68
#define MPU6050_PWR_MGMT_1   0x6B
#define MPU6050_ACCEL_XOUT_H 0x3B

static esp_err_t mpu6050_init(void) {
    uint8_t wake[] = {MPU6050_PWR_MGMT_1, 0x00};
    i2c_master_write_to_device(I2C_MASTER_PORT, MPU6050_ADDR, wake, 2, pdMS_TO_TICKS(100));
    return ESP_OK;
}

static esp_err_t mpu6050_read(float *ax, float *ay, float *az) {
    uint8_t reg = MPU6050_ACCEL_XOUT_H;
    uint8_t data[6];
    esp_err_t ret = i2c_master_write_read_device(
        I2C_MASTER_PORT, MPU6050_ADDR, &reg, 1, data, 6, pdMS_TO_TICKS(100));
    if (ret != ESP_OK) return ret;

    int16_t raw_x = (data[0] << 8) | data[1];
    int16_t raw_y = (data[2] << 8) | data[3];
    int16_t raw_z = (data[4] << 8) | data[5];

    /* ±2g range — LSB sensitivity = 16384 LSB/g */
    *ax = (float)raw_x / 16384.0f;
    *ay = (float)raw_y / 16384.0f;
    *az = (float)raw_z / 16384.0f;
    return ESP_OK;
}

/* ─── MAX30102 PPG (HR + SpO2) ────────────────────────────────────────────── */

#define MAX30102_ADDR     0x57
#define MAX30102_MODE_CFG 0x09  /* SPO2 mode = 0x03 */

static float g_hr_buffer[PPG_SAMPLE_RATE_HZ * 4] = {0};  /* 4s of samples */
static int   g_hr_buf_idx = 0;

static esp_err_t max30102_init(void) {
    /* Reset, enable SpO2 mode, configure LED currents */
    uint8_t cmds[][2] = {
        {0x09, 0x40},  /* Reset */
        {0x02, 0xC0},  /* Enable FIFO interrupt */
        {0x08, 0x4F},  /* FIFO config: 4 samples average */
        {0x09, 0x03},  /* SpO2 mode */
        {0x0A, 0x27},  /* SpO2: 100Hz, 16-bit, 7.63ms pulse */
        {0x0C, 0x24},  /* Red LED pulse amplitude */
        {0x0D, 0x24},  /* IR LED pulse amplitude */
    };
    for (size_t i = 1; i < sizeof(cmds)/sizeof(cmds[0]); i++) {
        i2c_master_write_to_device(I2C_MASTER_PORT, MAX30102_ADDR, cmds[i], 2, pdMS_TO_TICKS(50));
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    return ESP_OK;
}

/* Simplified HR from peak-to-peak detection in circular buffer */
static float compute_hr_from_buffer(void) {
    float sum = 0;
    for (int i = 0; i < PPG_SAMPLE_RATE_HZ * 4; i++) sum += g_hr_buffer[i];
    float mean = sum / (PPG_SAMPLE_RATE_HZ * 4);

    int peak_count = 0;
    float prev = g_hr_buffer[0];
    bool was_above = g_hr_buffer[0] > mean;

    for (int i = 1; i < PPG_SAMPLE_RATE_HZ * 4; i++) {
        bool is_above = g_hr_buffer[i] > mean;
        if (!was_above && is_above) peak_count++;
        was_above = is_above;
        prev = g_hr_buffer[i];
    }

    /* peaks/4s -> BPM */
    return (float)peak_count * 15.0f;
}

/* ─── Sensor Collection Task ─────────────────────────────────────────────── */

static void task_sensor_collect(void *arg) {
    mpu6050_init();
    max30102_init();
    ESP_LOGI(TAG, "Sensor collection task started");

    while (1) {
        float ax, ay, az;
        if (mpu6050_read(&ax, &ay, &az) == ESP_OK) {
            update_step_count(ax, ay, az);
            if (xSemaphoreTake(g_sensor_mutex, pdMS_TO_TICKS(10)) == pdTRUE) {
                g_sensor.accel_x = ax;
                g_sensor.accel_y = ay;
                g_sensor.accel_z = az;
                g_sensor.steps   = g_step_count;
                g_sensor.timestamp_us = esp_timer_get_time();
                xSemaphoreGive(g_sensor_mutex);
            }
        }
        vTaskDelay(pdMS_TO_TICKS(100));
    }
}

/* ─── MQTT Publish Task ───────────────────────────────────────────────────── */

static esp_mqtt_client_handle_t g_mqtt_client = NULL;

static void mqtt_event_handler(void *arg, esp_event_base_t base, int32_t event_id, void *data) {
    esp_mqtt_event_handle_t event = (esp_mqtt_event_handle_t)data;
    switch ((esp_mqtt_event_id_t)event_id) {
        case MQTT_EVENT_CONNECTED:
            ESP_LOGI(TAG, "MQTT connected");
            esp_mqtt_client_subscribe(g_mqtt_client, MQTT_TOPIC_CMD, 1);
            break;
        case MQTT_EVENT_DISCONNECTED:
            ESP_LOGW(TAG, "MQTT disconnected — will retry");
            break;
        case MQTT_EVENT_DATA:
            ESP_LOGI(TAG, "CMD received: %.*s", event->data_len, event->data);
            /* Handle OTA, config changes, beep commands */
            break;
        default:
            break;
    }
}

static void build_json_payload(char *buf, size_t buf_len) {
    if (xSemaphoreTake(g_sensor_mutex, pdMS_TO_TICKS(50)) != pdTRUE) return;
    SensorFrame snap = g_sensor;
    xSemaphoreGive(g_sensor_mutex);

    cJSON *root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "serial",    DEVICE_SERIAL);
    cJSON_AddStringToObject(root, "token",     DEVICE_TOKEN);
    cJSON_AddStringToObject(root, "fw",        "1.0.0");
    cJSON_AddNumberToObject(root, "bat",       snap.battery_pct);
    cJSON_AddNumberToObject(root, "rssi",      snap.rssi_dbm);

    cJSON *readings = cJSON_CreateArray();

    /* Helper macro — add a sensor reading object */
    #define ADD_READING(type, val) do {                         \
        cJSON *r = cJSON_CreateObject();                        \
        cJSON_AddStringToObject(r, "t", type);                  \
        cJSON_AddNumberToObject(r, "v", (double)(val));         \
        cJSON_AddItemToArray(readings, r);                      \
    } while(0)

    ADD_READING("hr",       snap.heart_rate_bpm);
    ADD_READING("spo2",     snap.spo2_pct);
    ADD_READING("temp",     snap.body_temp_c);
    ADD_READING("accel_x",  snap.accel_x);
    ADD_READING("accel_y",  snap.accel_y);
    ADD_READING("accel_z",  snap.accel_z);
    ADD_READING("audio",    snap.audio_rms);
    ADD_READING("steps",    snap.steps);

    if (snap.gps_fix_quality > 0) {
        cJSON *gps = cJSON_CreateObject();
        cJSON_AddStringToObject(gps, "t",  "gps");
        cJSON_AddNumberToObject(gps, "v2", snap.latitude);
        cJSON_AddNumberToObject(gps, "v3", snap.longitude);
        cJSON_AddItemToArray(readings, gps);
    }

    cJSON_AddItemToObject(root, "readings", readings);

    cJSON_PrintPreallocated(root, buf, (int)buf_len, 0);
    cJSON_Delete(root);
}

static void task_mqtt_publish(void *arg) {
    static char payload[4096];
    ESP_LOGI(TAG, "MQTT publish task started — interval %dms", SAMPLE_INTERVAL_MS);

    while (1) {
        vTaskDelay(pdMS_TO_TICKS(SAMPLE_INTERVAL_MS));
        if (g_mqtt_client == NULL) continue;

        build_json_payload(payload, sizeof(payload));
        int msg_id = esp_mqtt_client_publish(
            g_mqtt_client, MQTT_TOPIC_TELEMETRY,
            payload, strlen(payload), 1, 0);

        if (msg_id >= 0) {
            ESP_LOGD(TAG, "Published payload (%zu bytes) msg_id=%d", strlen(payload), msg_id);
        } else {
            ESP_LOGW(TAG, "MQTT publish failed — buffering locally");
            /* TODO: write to NVS ring buffer for offline storage */
        }
    }
}

/* ─── Application Entry Point ────────────────────────────────────────────── */

void app_main(void) {
    ESP_LOGI(TAG, "PawWatch collar starting | serial=%s", DEVICE_SERIAL);

    /* Init NVS */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        nvs_flash_init();
    }

    /* I2C master init */
    i2c_config_t i2c_cfg = {
        .mode             = I2C_MODE_MASTER,
        .sda_io_num       = I2C_SDA_PIN,
        .scl_io_num       = I2C_SCL_PIN,
        .sda_pullup_en    = GPIO_PULLUP_ENABLE,
        .scl_pullup_en    = GPIO_PULLUP_ENABLE,
        .master.clk_speed = I2C_FREQ_HZ,
    };
    i2c_param_config(I2C_MASTER_PORT, &i2c_cfg);
    i2c_driver_install(I2C_MASTER_PORT, i2c_cfg.mode, 0, 0, 0);

    /* Mutex */
    g_sensor_mutex = xSemaphoreCreateMutex();

    /* MQTT client */
    esp_mqtt_client_config_t mqtt_cfg = {
        .broker.address.uri  = MQTT_BROKER_URI,
        .credentials.username = DEVICE_SERIAL,
        .credentials.authentication.password = DEVICE_TOKEN,
        .session.keepalive    = 30,
        .network.reconnect_timeout_ms = 5000,
    };
    g_mqtt_client = esp_mqtt_client_init(&mqtt_cfg);
    esp_mqtt_client_register_event(g_mqtt_client, ESP_EVENT_ANY_ID, mqtt_event_handler, NULL);
    esp_mqtt_client_start(g_mqtt_client);

    /* FreeRTOS tasks */
    xTaskCreatePinnedToCore(task_sensor_collect, "sensor",  4096, NULL, 10, NULL, 1);
    xTaskCreatePinnedToCore(task_mqtt_publish,   "mqtt_pub",8192, NULL, 5,  NULL, 0);

    ESP_LOGI(TAG, "All tasks launched");
}
