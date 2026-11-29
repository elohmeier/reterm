// reTerminal E1004 board support: the 13.3-inch six-color panel, the IQS323
// capacitive controls, and the device's QR screens. The upload session, UART
// protocol, provisioning, and persistence all live in the shared reterm lib.
#include <Arduino.h>
#include <SPI.h>
#include <Wire.h>
#include <GxEPD2_7C.h>
#include <driver/gpio.h>
#include <esp_rom_sys.h>
#include <esp_sleep.h>
#include <esp_wake_stub.h>
#include <soc/gpio_sig_map.h>
#include <soc/gpio_struct.h>
#include <soc/io_mux_reg.h>
#include <soc/rtc.h>
#include <soc/rtc_cntl_reg.h>
#include <qrcode.h>
#include <reterm.h>

#include "GxEPD2_T133A01_1200x1600.h"

namespace {
constexpr int kSck = 7;
constexpr int kMiso = 8;
constexpr int kMosi = 9;
constexpr int kCs = 10;
constexpr int kDc = 11;
constexpr int kCs1 = 2;
constexpr int kReset = 38;
constexpr int kBusy = 13;
constexpr int kEnable = 12;
constexpr int kSdEnPin = 16;
constexpr int kBatEnPin = 21;
constexpr int kLedPin = 48;
// Onboard I2C0 carries the SY6974B charger PMIC (0x6B) and SHT40 T/RH sensor
// (0x44); kept on Wire1 so it stays isolated from the IQS323 on Wire (39/40).
constexpr int kSensorSda = 19;
constexpr int kSensorScl = 20;
constexpr uint8_t kPmicAddress = 0x6B;
constexpr uint8_t kSht40Address = 0x44;
// The three E1004 capacitive controls are channels of an IQS323. Its shared
// active-low RDY/interrupt output is wired to ESP32-S3 GPIO 3.
constexpr gpio_num_t kButton = GPIO_NUM_3;
constexpr int kTouchSda = 39;
constexpr int kTouchScl = 40;
constexpr uint8_t kTouchAddress = 0x44;
// Measured 0..100% battery discharge curve (mV) from Seeed SenseCraft HMI
// (reterminal_e1004/config.h). Index is state of charge in percent.
constexpr uint16_t kBatteryCurveMv[101] = {
    3090, 3092, 3181, 3245, 3292, 3320, 3337, 3351, 3361, 3369,
    3377, 3384, 3392, 3402, 3411, 3421, 3430, 3438, 3447, 3454,
    3461, 3468, 3475, 3481, 3486, 3492, 3497, 3502, 3506, 3511,
    3515, 3519, 3523, 3527, 3531, 3535, 3539, 3542, 3546, 3550,
    3554, 3558, 3562, 3566, 3570, 3575, 3579, 3585, 3590, 3595,
    3601, 3607, 3613, 3620, 3627, 3634, 3643, 3651, 3660, 3670,
    3680, 3691, 3701, 3712, 3723, 3733, 3744, 3753, 3763, 3772,
    3781, 3790, 3798, 3807, 3814, 3822, 3831, 3841, 3851, 3861,
    3871, 3881, 3891, 3900, 3909, 3916, 3924, 3931, 3938, 3945,
    3955, 3965, 3976, 3987, 3998, 4010, 4022, 4034, 4047, 4061,
    4113,
};
// IQS323 register 0x10..0x18 (18 bytes): SYSTEM_STATUS[2], GESTURES[2],
// SLIDER[2], CH0..CH2 COUNTS[2]+LTA[2]. Byte 1 of SYSTEM_STATUS carries
// per-channel proximity (bits 0/2/4) and touch (bits 1/3/5) flags.
constexpr size_t kTouchFrameBytes = 18;
constexpr uint8_t kTouchShowResetMask = 1u << 7;  // SYSTEM_STATUS byte 0
constexpr uint8_t kTouchAckResetMask = 1u << 0;   // SYSTEM_CONTROL byte 0
constexpr uint8_t kTouchEventModeMask = 1u << 7;  // SYSTEM_CONTROL byte 0
constexpr uint8_t kTouchCh0ProxMask = 1u << 0;
constexpr uint8_t kTouchCh0Mask = 1u << 1;      // left
constexpr uint8_t kTouchCh1ProxMask = 1u << 2;
constexpr uint8_t kTouchCh1Mask = 1u << 3;      // middle
constexpr uint8_t kTouchCh2ProxMask = 1u << 4;
constexpr uint8_t kTouchCh2Mask = 1u << 5;      // right

// Deep-sleep RTC wake stub capture. The IQS323's RDY comms window closes in
// ~100 ms and quick left/right taps release before the ESP32-S3 finishes cold
// booting from flash (~250-350 ms). Reading 0x10..0x18 in RTC IRAM right after
// EXT0 wakes the chip latches the tapped channel while the finger is still
// down and RDY is still low.
RTC_DATA_ATTR uint8_t g_wakeTouchValid = 0;
RTC_DATA_ATTR uint8_t g_wakeTouchFrame[kTouchFrameBytes] = {};

static inline __attribute__((always_inline)) void stubFeedWdt() {
  REG_WRITE(RTC_CNTL_WDTFEED_REG, RTC_CNTL_WDT_FEED);
}

static inline __attribute__((always_inline)) void stubSdaHigh() {
  GPIO.out1_w1ts.data = (1u << (kTouchSda - 32));
}

static inline __attribute__((always_inline)) void stubSdaLow() {
  GPIO.out1_w1tc.data = (1u << (kTouchSda - 32));
}

static inline __attribute__((always_inline)) bool stubSdaRead() {
  return (GPIO.in1.data & (1u << (kTouchSda - 32))) != 0;
}

static inline __attribute__((always_inline)) void stubSclLow() {
  GPIO.out1_w1tc.data = (1u << (kTouchScl - 32));
}

static inline __attribute__((always_inline)) void stubSclHigh() {
  GPIO.out1_w1ts.data = (1u << (kTouchScl - 32));
  // Honor IQS323 clock stretching up to ~500 us.
  for (int i = 0; i < 100; ++i) {
    if (GPIO.in1.data & (1u << (kTouchScl - 32))) break;
    esp_rom_delay_us(5);
  }
}

static inline __attribute__((always_inline)) void stubI2cStart() {
  stubSdaHigh();
  stubSclHigh();
  esp_rom_delay_us(6);
  stubSdaLow();
  esp_rom_delay_us(6);
  stubSclLow();
  esp_rom_delay_us(6);
}

static inline __attribute__((always_inline)) void stubI2cStop() {
  stubSdaLow();
  stubSclLow();
  esp_rom_delay_us(6);
  stubSclHigh();
  esp_rom_delay_us(6);
  stubSdaHigh();
  esp_rom_delay_us(6);
}

static inline __attribute__((always_inline)) bool stubI2cWriteByte(uint8_t byte) {
  for (int bit = 7; bit >= 0; --bit) {
    stubSclLow();
    esp_rom_delay_us(4);
    if (byte & (1u << bit)) {
      stubSdaHigh();
    } else {
      stubSdaLow();
    }
    esp_rom_delay_us(4);
    stubSclHigh();
    esp_rom_delay_us(6);
    stubFeedWdt();
  }
  stubSclLow();
  esp_rom_delay_us(4);
  stubSdaHigh();
  esp_rom_delay_us(4);
  stubSclHigh();
  esp_rom_delay_us(4);
  const bool ack = !stubSdaRead();
  esp_rom_delay_us(4);
  stubSclLow();
  esp_rom_delay_us(6);
  return ack;
}

static inline __attribute__((always_inline)) uint8_t stubI2cReadByte(bool ack) {
  uint8_t byte = 0;
  stubSdaHigh();
  for (int bit = 7; bit >= 0; --bit) {
    stubSclLow();
    esp_rom_delay_us(6);
    stubSclHigh();
    esp_rom_delay_us(4);
    if (stubSdaRead()) byte |= uint8_t(1u << bit);
    esp_rom_delay_us(4);
    stubFeedWdt();
  }
  stubSclLow();
  esp_rom_delay_us(4);
  if (ack) {
    stubSdaLow();
  } else {
    stubSdaHigh();
  }
  esp_rom_delay_us(4);
  stubSclHigh();
  esp_rom_delay_us(6);
  stubSclLow();
  esp_rom_delay_us(6);
  return byte;
}

// Runs in RTC IRAM before the flash bootloader starts; must touch only RTC
// data, ROM helpers, and direct hardware registers (never DROM/flash tables).
extern "C" void RTC_IRAM_ATTR e1004TouchWakeStub(void) {
  g_wakeTouchValid = 0;
  if (esp_wake_stub_get_wakeup_cause() & RTC_EXT0_TRIG_EN) {
    // Configure GPIO 39 (SDA) and GPIO 40 (SCL) as open-drain GPIO with pull-up.
    PIN_FUNC_SELECT(IO_MUX_GPIO39_REG, PIN_FUNC_GPIO);
    PIN_INPUT_ENABLE(IO_MUX_GPIO39_REG);
    PIN_PULLUP_EN(IO_MUX_GPIO39_REG);
    GPIO.func_out_sel_cfg[kTouchSda].func_sel = SIG_GPIO_OUT_IDX;
    GPIO.pin[kTouchSda].pad_driver = 1;

    PIN_FUNC_SELECT(IO_MUX_GPIO40_REG, PIN_FUNC_GPIO);
    PIN_INPUT_ENABLE(IO_MUX_GPIO40_REG);
    PIN_PULLUP_EN(IO_MUX_GPIO40_REG);
    GPIO.func_out_sel_cfg[kTouchScl].func_sel = SIG_GPIO_OUT_IDX;
    GPIO.pin[kTouchScl].pad_driver = 1;

    stubSdaHigh();
    stubSclHigh();
    GPIO.enable1_w1ts.data =
        (1u << (kTouchSda - 32)) | (1u << (kTouchScl - 32));
    esp_rom_delay_us(20);

    bool ok = false;
    stubI2cStart();
    if (stubI2cWriteByte(uint8_t((kTouchAddress << 1) | 0u)) &&
        stubI2cWriteByte(0x10u)) {
      stubI2cStart();
      if (stubI2cWriteByte(uint8_t((kTouchAddress << 1) | 1u))) {
        for (size_t i = 0; i < kTouchFrameBytes; ++i) {
          g_wakeTouchFrame[i] = stubI2cReadByte(i + 1 < kTouchFrameBytes);
        }
        ok = true;
      }
    }
    stubI2cStop();
    g_wakeTouchValid = ok ? 1 : 0;
  }
  esp_default_wake_deep_sleep();
}

SPIClass epaperSpi(HSPI);
GxEPD2_7C<GxEPD2_T133A01_1200x1600, 40> display(
    GxEPD2_T133A01_1200x1600(kCs, kDc, kReset, kBusy, kCs1, kEnable));

bool g_spiReady = false;
bool g_displayReady = false;
bool g_panelPowerReleased = false;
bool g_suppressButtonWake = false;
bool g_wifiResetHold = false;

void ensureDisplayInit() {
  if (g_displayReady) return;
  // Release deep-sleep pad holds on the panel rail and control lines before
  // display.init() drives them again.
  gpio_deep_sleep_hold_dis();
  gpio_hold_dis(gpio_num_t(kEnable));
  gpio_hold_dis(gpio_num_t(kCs));
  gpio_hold_dis(gpio_num_t(kCs1));
  gpio_hold_dis(gpio_num_t(kDc));
  gpio_hold_dis(gpio_num_t(kReset));
  g_panelPowerReleased = true;
  if (!g_spiReady) {
    epaperSpi.begin(kSck, kMiso, kMosi, -1);
    display.epd2.selectSPI(epaperSpi,
                           SPISettings(10000000, MSBFIRST, SPI_MODE0));
    g_spiReady = true;
  }
  display.init(0);
  display.setRotation(0);
  g_displayReady = true;
}

uint8_t sht40Crc8(uint8_t msb, uint8_t lsb) {
  uint8_t crc = 0xFF;
  const uint8_t bytes[2] = {msb, lsb};
  for (uint8_t b : bytes) {
    crc ^= b;
    for (int bit = 0; bit < 8; ++bit) {
      crc = (crc & 0x80) ? uint8_t((crc << 1) ^ 0x31) : uint8_t(crc << 1);
    }
  }
  return crc;
}

int e1004BatteryPercent(int millivolts) {
  if (millivolts <= int(kBatteryCurveMv[0])) return 0;
  if (millivolts >= int(kBatteryCurveMv[100])) return 100;
  for (int pct = 0; pct < 100; ++pct) {
    const int lo = int(kBatteryCurveMv[pct]);
    const int hi = int(kBatteryCurveMv[pct + 1]);
    if (millivolts >= lo && millivolts <= hi) {
      if (hi == lo) return pct + 1;
      // Round to nearest integer percent within the 1% bracket.
      return pct + ((millivolts - lo) * 2 >= (hi - lo) ? 1 : 0);
    }
  }
  return 100;
}

reterm::Telemetry readBoardTelemetry() {
  reterm::Telemetry out{};
  Wire1.begin(kSensorSda, kSensorScl, 100000);

  // SY6974B REG08 (STAT0): bit 2 = PG_STAT (USB power good),
  // bits 4:3 = CHRG_STAT (0=not_charging, 1=pre_charge, 2=fast_charge, 3=done).
  Wire1.beginTransmission(kPmicAddress);
  Wire1.write(0x08);
  if (Wire1.endTransmission(false) == 0 &&
      Wire1.requestFrom(kPmicAddress, uint8_t(1)) == 1) {
    const uint8_t stat0 = Wire1.read();
    const uint8_t chrg = (stat0 >> 3) & 0x03;
    static constexpr const char *kStates[4] = {
        "not_charging", "pre_charge", "fast_charge", "done"};
    out.hasCharger = true;
    out.usbConnected = (stat0 & (1u << 2)) != 0;
    out.charging = (chrg == 1 || chrg == 2);
    out.chargeState = kStates[chrg];
  }

  // SHT40 high-precision single-shot measurement (0xFD). The sensor returns to
  // ~0.4 uA idle automatically after returning the 6-byte reading.
  Wire1.beginTransmission(kSht40Address);
  Wire1.write(0xFD);
  if (Wire1.endTransmission() == 0) {
    delay(10);
    if (Wire1.requestFrom(kSht40Address, uint8_t(6)) == 6) {
      uint8_t buf[6];
      for (int i = 0; i < 6; ++i) buf[i] = Wire1.read();
      if (sht40Crc8(buf[0], buf[1]) == buf[2] &&
          sht40Crc8(buf[3], buf[4]) == buf[5]) {
        const uint16_t rawT = (uint16_t(buf[0]) << 8) | buf[1];
        const uint16_t rawRh = (uint16_t(buf[3]) << 8) | buf[4];
        out.hasEnv = true;
        out.temperatureC = -45.0f + 175.0f * (float(rawT) / 65535.0f);
        float rh = -6.0f + 125.0f * (float(rawRh) / 65535.0f);
        if (rh < 0.0f) rh = 0.0f;
        if (rh > 100.0f) rh = 100.0f;
        out.humidityPct = rh;
      }
    }
  }

  Wire1.end();
  return out;
}

bool openTouchWindow() {
  if (digitalRead(kButton) == LOW) return true;
  Wire.beginTransmission(kTouchAddress);
  Wire.write(0xff);
  if (Wire.endTransmission() != 0) return false;
  const uint32_t deadline = millis() + 100;
  while (digitalRead(kButton) == HIGH && int32_t(deadline - millis()) > 0) delay(1);
  return digitalRead(kButton) == LOW;
}

bool writeTouchRegisters(uint8_t address, const uint8_t *data, size_t length) {
  if (!openTouchWindow()) return false;
  Wire.beginTransmission(kTouchAddress);
  Wire.write(address);
  for (size_t i = 0; i < length; ++i) Wire.write(data[i]);
  const bool ok = Wire.endTransmission(true) == 0;
  delay(2);
  return ok;
}

bool writeTouchRegister(uint8_t address, uint8_t value) {
  return writeTouchRegisters(address, &value, 1);
}

bool readTouchRegister(uint8_t address, uint8_t *data, size_t length) {
  if (!openTouchWindow()) return false;
  Wire.beginTransmission(kTouchAddress);
  Wire.write(address);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(kTouchAddress, length) != length) return false;
  for (size_t i = 0; i < length; ++i) data[i] = Wire.read();
  delay(2);
  return true;
}

void prepareTouchWake() {
  // Read SYSTEM_STATUS first to detect SHOW_RESET and clear any pending event.
  uint8_t status[kTouchFrameBytes] = {};
  const bool hadStatus = readTouchRegister(0x10, status, 2);
  const bool showReset = hadStatus && (status[0] & kTouchShowResetMask);

  // Tap mode: GESTURE_SELECT=0x09, EVENTS_ENABLE=0x02 (touch events only).
  writeTouchRegister(0xa0, 0x09);
  writeTouchRegister(0xd3, 0x02);

  // Preserve both bytes of the 16-bit SYSTEM_CONTROL (0xC0) register while
  // enabling Event Mode (and acknowledging SHOW_RESET if present, otherwise
  // the IQS323 stays in streaming mode and ignores Event Mode).
  uint8_t control[2] = {};
  if (readTouchRegister(0xc0, control, sizeof(control))) {
    control[0] |= kTouchEventModeMask;
    if (showReset) control[0] |= kTouchAckResetMask;
    writeTouchRegisters(0xc0, control, sizeof(control));
  }

  // Acknowledge any event that led us here. If a pad is still held, wait
  // briefly for release and acknowledge that transition so RDY sits HIGH
  // before EXT0 deep sleep is armed.
  readTouchRegister(0x10, status, sizeof(status));
  const uint32_t releaseDeadline = millis() + 1500;
  while (digitalRead(kButton) == LOW &&
         int32_t(releaseDeadline - millis()) > 0) delay(10);
  if (digitalRead(kButton) == LOW) readTouchRegister(0x10, status, sizeof(status));
}

void drawProvisionQr(const String &ssid, const String &password) {
  constexpr uint8_t version = 5;
  const String wifiQr = "WIFI:T:WPA;S:" + ssid + ";P:" + password + ";;";
  uint8_t qrData[qrcode_getBufferSize(version)];
  QRCode qr;
  qrcode_initText(&qr, qrData, version, ECC_LOW, wifiQr.c_str());
  const int16_t scale = 18;
  const int16_t qrPixels = qr.size * scale;
  const int16_t left = (1200 - qrPixels) / 2;
  const int16_t top = 285;

  display.setFullWindow();
  display.firstPage();
  uint16_t page = 0;
  do {
    display.fillScreen(GxEPD_WHITE);
    display.setTextColor(GxEPD_BLUE);
    display.setTextSize(4);
    display.setCursor(185, 115);
    display.print("SET UP WI-FI");
    display.setTextColor(GxEPD_BLACK);
    display.setTextSize(2);
    display.setCursor(215, 210);
    display.print("Scan to join the temporary network");
    reterm::drawQrModules(display, qr, left, top, scale,
                          page * display.pageHeight(),
                          (page + 1) * display.pageHeight(), GxEPD_BLACK);
    ++page;
    display.setTextColor(GxEPD_GREEN);
    display.setTextSize(2);
    display.setCursor(170, 1120);
    display.print("A setup page should open automatically");
    display.setTextColor(GxEPD_RED);
    display.setCursor(155, 1210);
    display.print("Otherwise visit http://192.168.4.1");
    display.setTextColor(GxEPD_BLACK);
    display.setTextSize(1);
    display.setCursor(140, 1320);
    display.print("Network: ");
    display.print(ssid);
    display.setCursor(140, 1380);
    display.print("Password: ");
    display.print(password);
  } while (display.nextPage());
}

void drawUploadQr(const String &url) {
  constexpr uint8_t version = 10;
  uint8_t qrData[qrcode_getBufferSize(version)];
  QRCode qr;
  qrcode_initText(&qr, qrData, version, ECC_LOW, url.c_str());
  const int16_t scale = 14;
  const int16_t qrPixels = qr.size * scale;
  const int16_t left = (1200 - qrPixels) / 2;
  const int16_t top = 300;

  display.setFullWindow();
  display.firstPage();
  uint16_t page = 0;
  do {
    display.fillScreen(GxEPD_WHITE);
    display.setTextColor(GxEPD_BLUE);
    display.setTextSize(4);
    display.setCursor(215, 120);
    display.print("SEND A PHOTO");
    display.setTextColor(GxEPD_BLACK);
    display.setTextSize(2);
    display.setCursor(265, 220);
    display.print("Scan within five minutes");
    reterm::drawQrModules(display, qr, left, top, scale,
                          page * display.pageHeight(),
                          (page + 1) * display.pageHeight(), GxEPD_BLACK);
    ++page;
    display.setTextColor(GxEPD_GREEN);
    display.setTextSize(2);
    display.setCursor(190, 1220);
    display.print("Choose, crop, preview, upload!");
  } while (display.nextPage());
}

class E1004Board final : public reterm::Board {
 public:
  const char *model() const override { return "reterminal-e1004"; }
  const char *hostname() const override { return "reterm-e1004"; }
  const char *uartName() const override { return "E1004"; }
  reterm::Geometry geometry() const override { return {1200, 1600, 1200 / 2}; }
  const char *statusJson() const override {
    return "{\"model\":\"reterminal-e1004\",\"width\":1200,"
           "\"height\":1600,\"bytes\":960000,"
           "\"format\":\"gxepd2-4bpp\","
           "\"encodings\":[\"raw\",\"r6pack\"],"
           "\"palette\":[\"black\",\"white\",\"green\","
           "\"blue\",\"red\",\"yellow\"]}";
  }
  bool supportsR6Pack() const override { return true; }
  uint32_t returnHomeSeconds() const override { return 0; }
  int batteryPercent(int millivolts) const override {
    return e1004BatteryPercent(millivolts);
  }
  reterm::Telemetry readTelemetry() const override {
    return readBoardTelemetry();
  }
  void writeRow(const uint8_t *row, int16_t y) override {
    ensureDisplayInit();
    display.epd2.writeNative(row, nullptr, 0, y, 1200, 1);
  }
  void refresh() override {
    ensureDisplayInit();
    display.epd2.refresh(false);
  }
  void hibernate() override {
    if (!g_displayReady) return;
    display.hibernate();
    g_displayReady = false;
  }
  void drawProvisionScreen(const String &ssid, const String &password) override {
    ensureDisplayInit();
    drawProvisionQr(ssid, password);
  }
  void drawUploadScreen(const String &url) override {
    ensureDisplayInit();
    drawUploadQr(url);
  }
  bool wokeByButton() const override {
    if (g_suppressButtonWake) return false;
    return esp_sleep_get_wakeup_cause() == ESP_SLEEP_WAKEUP_EXT0 ||
           digitalRead(kButton) == LOW;
  }
  bool wakeHoldRequestsWifiReset() override { return g_wifiResetHold; }
  void prepareSleep() override {
    pinMode(kButton, INPUT_PULLUP);
    prepareTouchWake();
    g_wakeTouchValid = 0;
    esp_set_deep_sleep_wake_stub(&e1004TouchWakeStub);
    esp_sleep_enable_ext0_wakeup(kButton, 0);

    // Park peripheral load switches and LED LOW and latch them through deep
    // sleep so nothing floats or leaks once the digital IO domain powers down.
    const int quietPins[] = {kBatEnPin, kLedPin, kSdEnPin};
    for (int pin : quietPins) {
      gpio_hold_dis(gpio_num_t(pin));
      pinMode(pin, OUTPUT);
      digitalWrite(pin, LOW);
      gpio_hold_en(gpio_num_t(pin));
    }

    // The bistable panel keeps its image unpowered, but its rail otherwise
    // stays energized through deep sleep. Drive panel-facing control lines LOW
    // before cutting VDD so they cannot back-feed through ESD diodes once the
    // rail collapses, then latch all five pins LOW. On sleep wakes that never
    // initialized the panel, keep the existing holds undisturbed.
    if (g_displayReady) {
      display.hibernate();
      g_displayReady = false;
    }
    if (g_panelPowerReleased) {
      const int panelSignals[] = {kCs, kCs1, kDc, kReset};
      for (int pin : panelSignals) {
        pinMode(pin, OUTPUT);
        digitalWrite(pin, LOW);
      }
      delay(50);
      pinMode(kEnable, OUTPUT);
      digitalWrite(kEnable, LOW);
      gpio_hold_en(gpio_num_t(kEnable));
      for (int pin : panelSignals) gpio_hold_en(gpio_num_t(pin));
    }
    gpio_deep_sleep_hold_en();
  }
};

E1004Board board;

enum class TouchPad : uint8_t { None, Left, Middle, Right };

const char *touchPadName(TouchPad pad) {
  switch (pad) {
    case TouchPad::Left: return "LEFT";
    case TouchPad::Middle: return "MIDDLE";
    case TouchPad::Right: return "RIGHT";
    default: return "NONE";
  }
}

bool readTouchStatus(uint8_t status[2]) {
  return readTouchRegister(0x10, status, 2);
}

bool readTouchFrame(uint8_t frame[kTouchFrameBytes]) {
  return readTouchRegister(0x10, frame, kTouchFrameBytes);
}

TouchPad classifyTouchPad(const uint8_t frame[kTouchFrameBytes],
                          int32_t deltas[3]) {
  for (int ch = 0; ch < 3; ++ch) {
    const size_t off = 6 + size_t(ch) * 4;
    const uint16_t counts = uint16_t(frame[off]) | (uint16_t(frame[off + 1]) << 8);
    const uint16_t lta = uint16_t(frame[off + 2]) | (uint16_t(frame[off + 3]) << 8);
    int32_t diff = int32_t(lta) - int32_t(counts);
    if (diff < 0) diff = -diff;
    deltas[ch] = diff;
  }

  auto pickStrongest = [&](uint8_t chMask) -> TouchPad {
    int best = -1;
    int32_t bestDelta = -1;
    for (int ch = 0; ch < 3; ++ch) {
      if (!(chMask & (1u << ch))) continue;
      if (best < 0 || deltas[ch] > bestDelta) {
        best = ch;
        bestDelta = deltas[ch];
      }
    }
    if (best == 0) return TouchPad::Left;
    if (best == 1) return TouchPad::Middle;
    if (best == 2) return TouchPad::Right;
    return TouchPad::None;
  };

  const uint8_t s1 = frame[1];
  // Prefer touch flags; when a finger brushes an adjacent pad, break ties
  // using the per-channel LTA-vs-counts delta instead of dropping the tap.
  const uint8_t touchBits =
      ((s1 & kTouchCh0Mask) ? 1u : 0u) |
      ((s1 & kTouchCh1Mask) ? 2u : 0u) |
      ((s1 & kTouchCh2Mask) ? 4u : 0u);
  if (touchBits) return pickStrongest(touchBits);

  // If a brief tap already fell below the touch threshold, check proximity.
  const uint8_t proxBits =
      ((s1 & kTouchCh0ProxMask) ? 1u : 0u) |
      ((s1 & kTouchCh1ProxMask) ? 2u : 0u) |
      ((s1 & kTouchCh2ProxMask) ? 4u : 0u);
  if (proxBits) return pickStrongest(proxBits);

  // Final fallback: residual capacitive delta when flags just cleared.
  int best = 0;
  int32_t second = 0;
  for (int ch = 1; ch < 3; ++ch) {
    if (deltas[ch] > deltas[best]) {
      second = deltas[best];
      best = ch;
    } else if (deltas[ch] > second) {
      second = deltas[ch];
    }
  }
  if (deltas[best] >= 15 && deltas[best] >= second + 6) {
    return pickStrongest(uint8_t(1u << best));
  }
  return TouchPad::None;
}

// Measures how long any bit in `holdMask` stays asserted in register 0x10
// byte 1, up to `maxMs`. Prefers natural RDY windows (event mode signals both
// touch and release) and falls back to gentle 250 ms polling so we never
// trigger the IQS323's force-comms lockup.
uint32_t measureTouchHold(uint8_t holdMask, uint32_t startedAt, uint32_t maxMs,
                          uint32_t leadMs) {
  uint8_t status[2] = {};
  if (!readTouchStatus(status) || !(status[1] & holdMask)) {
    return 0;  // already released by the time setup() reached us
  }
  uint32_t lastPoll = millis();
  while (millis() - startedAt + leadMs < maxMs) {
    delay(20);
    const bool rdy = digitalRead(kButton) == LOW;
    if (!rdy && millis() - lastPoll < 250) continue;
    lastPoll = millis();
    if (readTouchStatus(status) && !(status[1] & holdMask)) break;
  }
  return (millis() - startedAt) + leadMs;
}

void handleTouchWake(bool touchOk, bool fromStub,
                     const uint8_t touchFrame[kTouchFrameBytes],
                     uint32_t touchWakeMs) {
  int32_t deltas[3] = {};
  const TouchPad pad =
      touchOk ? classifyTouchPad(touchFrame, deltas) : TouchPad::None;
  Serial.printf(
      "E1004 touch status: ok=%d stub=%d s0=0x%02x s1=0x%02x d=[%ld,%ld,%ld] -> %s\n",
      touchOk ? 1 : 0, fromStub ? 1 : 0, touchFrame[0], touchFrame[1],
      (long)deltas[0], (long)deltas[1], (long)deltas[2], touchPadName(pad));

  const size_t pages = reterm::pageCount();
  if (pages > 1 && pad == TouchPad::Left) {
    const int count = int(pages);
    const int cur = reterm::shownPage() >= 0 ? reterm::shownPage() : 0;
    const int prev = (cur - 1 + count) % count;
    Serial.printf("E1004 touch LEFT: offline page %d -> %d\n", cur, prev);
    reterm::showPage(size_t(prev));
    g_suppressButtonWake = true;
    return;
  }
  if (pages > 1 && pad == TouchPad::Right) {
    const int count = int(pages);
    const int cur = reterm::shownPage() >= 0 ? reterm::shownPage() : 0;
    const int next = (cur + 1) % count;
    Serial.printf("E1004 touch RIGHT: offline page %d -> %d\n", cur, next);
    reterm::showPage(size_t(next));
    g_suppressButtonWake = true;
    return;
  }

  // Middle pad (or any pad when no multi-page deck exists): classify by hold
  // duration. Account for ~250 ms of cold-boot latency when the pad is still
  // held at setup().
  uint8_t activeMask =
      touchOk ? uint8_t(touchFrame[1] & (kTouchCh0Mask | kTouchCh1Mask | kTouchCh2Mask))
              : 0;
  if (!activeMask && pad != TouchPad::None) {
    activeMask = kTouchCh0Mask | kTouchCh1Mask | kTouchCh2Mask;
  }
  const uint32_t held =
      activeMask ? measureTouchHold(activeMask, touchWakeMs, 5000,
                                    fromStub ? 250 : 0)
                 : 0;
  Serial.printf("E1004 touch MIDDLE hold = %lu ms\n", (unsigned long)held);

  if (held >= 5000) {
    g_wifiResetHold = true;
    return;  // run() forgets Wi-Fi credentials and opens provisioning
  }
  if (held >= 1200 || !reterm::status().brokerConfigured) {
    return;  // run() starts a QR upload session
  }
  // Short tap with a broker configured: check in right away to pull any queued
  // photo, then go back to sleep without opening a QR session.
  bool changed = false;
  reterm::checkInNow(changed);
  Serial.printf("E1004 quick check-in done (changed=%d)\n", changed ? 1 : 0);
  g_suppressButtonWake = true;
}
}  // namespace

void setup() {
  const esp_sleep_wakeup_cause_t wakeCause = esp_sleep_get_wakeup_cause();
  g_panelPowerReleased = (wakeCause == ESP_SLEEP_WAKEUP_UNDEFINED);
  // Release the battery divider enable hold before reterm::begin() samples VBAT
  // (keep the panel holds untouched unless ensureDisplayInit() runs).
  gpio_hold_dis(gpio_num_t(kBatEnPin));

  Wire.begin(kTouchSda, kTouchScl);
  Wire.setClock(100000);
  pinMode(kButton, INPUT_PULLUP);

  // Prefer the RTC wake stub's immediate 18-byte capture on EXT0 wakes so
  // brief left/right taps are preserved across ESP32-S3 boot latency.
  const uint32_t touchWakeMs = millis();
  uint8_t touchFrame[kTouchFrameBytes] = {};
  bool touchOk = false;
  bool fromStub = false;
  if (wakeCause == ESP_SLEEP_WAKEUP_EXT0) {
    if (g_wakeTouchValid) {
      memcpy(touchFrame, g_wakeTouchFrame, kTouchFrameBytes);
      g_wakeTouchValid = 0;
      touchOk = true;
      fromStub = true;
    } else {
      touchOk = readTouchFrame(touchFrame);
    }
  } else {
    g_wakeTouchValid = 0;
  }

  Serial.begin(reterm::kImageBaud);
  // Only workbench tools after power-on/reset need the host to catch up.
  if (wakeCause == ESP_SLEEP_WAKEUP_UNDEFINED) delay(200);
  Serial.println("reterm E1004 custom color card: boot");

  reterm::begin(board);
  if (wakeCause == ESP_SLEEP_WAKEUP_EXT0) {
    handleTouchWake(touchOk, fromStub, touchFrame, touchWakeMs);
  }
  reterm::run(board);
}

void loop() { delay(1000); }
