// reTerminal E1004 board support: the 13.3-inch six-color panel, the IQS323
// capacitive controls, and the device's QR screens. The upload session, UART
// protocol, provisioning, and persistence all live in the shared reterm lib.
#include <Arduino.h>
#include <SPI.h>
#include <Wire.h>
#include <GxEPD2_7C.h>
#include <driver/gpio.h>
#include <esp_sleep.h>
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
// The three E1004 capacitive controls are channels of an IQS323. Its shared
// active-low RDY/interrupt output is wired to ESP32-S3 GPIO 3.
constexpr gpio_num_t kButton = GPIO_NUM_3;
constexpr int kTouchSda = 39;
constexpr int kTouchScl = 40;
constexpr uint8_t kTouchAddress = 0x44;
// IQS323 register 0x10 (SYSTEM_STATUS, 2 bytes): byte 1 carries per-channel
// proximity (bits 0/2/4) and touch (bits 1/3/5) flags for CH0/CH1/CH2.
constexpr uint8_t kTouchCh0ProxMask = 1u << 0;
constexpr uint8_t kTouchCh0Mask = 1u << 1;      // left
constexpr uint8_t kTouchCh1ProxMask = 1u << 2;
constexpr uint8_t kTouchCh1Mask = 1u << 3;      // middle
constexpr uint8_t kTouchCh2ProxMask = 1u << 4;
constexpr uint8_t kTouchCh2Mask = 1u << 5;      // right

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
  // Release the deep-sleep latch on the panel rail before display.init()
  // drives it high again.
  gpio_deep_sleep_hold_dis();
  gpio_hold_dis(gpio_num_t(kEnable));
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

bool openTouchWindow() {
  if (digitalRead(kButton) == LOW) return true;
  Wire.beginTransmission(kTouchAddress);
  Wire.write(0xff);
  if (Wire.endTransmission() != 0) return false;
  const uint32_t deadline = millis() + 100;
  while (digitalRead(kButton) == HIGH && int32_t(deadline - millis()) > 0) delay(1);
  return digitalRead(kButton) == LOW;
}

bool writeTouchRegister(uint8_t address, uint8_t value) {
  if (!openTouchWindow()) return false;
  Wire.beginTransmission(kTouchAddress);
  Wire.write(address);
  Wire.write(value);
  return Wire.endTransmission() == 0;
}

bool readTouchRegister(uint8_t address, uint8_t *data, size_t length) {
  if (!openTouchWindow()) return false;
  Wire.beginTransmission(kTouchAddress);
  Wire.write(address);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(kTouchAddress, length) != length) return false;
  for (size_t i = 0; i < length; ++i) data[i] = Wire.read();
  return true;
}

void prepareTouchWake() {
  // Tap mode reports changes from any of the three channels. Event mode then
  // keeps RDY high during sleep except for a real touch/release event.
  writeTouchRegister(0xa0, 0x09);
  writeTouchRegister(0xd3, 0x02);
  uint8_t control[2] = {};
  if (readTouchRegister(0xc0, control, sizeof(control))) {
    writeTouchRegister(0xc0, control[0] | 0x80);
  }

  // Reading status acknowledges any event that led us here. If a control is
  // still held, wait briefly for release and acknowledge that transition too.
  uint8_t status[18];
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
    esp_sleep_enable_ext0_wakeup(kButton, 0);
    // The bistable panel keeps its image unpowered, but its rail otherwise
    // stays energized through deep sleep. Cut it and latch the pin low; the
    // other panel lines float in deep sleep, so nothing backfeeds the rail.
    // On sleep wakes that never initialized the panel, keep the existing hold
    // undisturbed so the rail never glitches.
    if (g_displayReady) {
      display.hibernate();
      g_displayReady = false;
    }
    if (g_panelPowerReleased) {
      digitalWrite(kEnable, LOW);
      pinMode(kEnable, OUTPUT);
      digitalWrite(kEnable, LOW);
      gpio_hold_en(gpio_num_t(kEnable));
      gpio_deep_sleep_hold_en();
    } else {
      gpio_deep_sleep_hold_en();
    }
  }
};

E1004Board board;

bool readTouchStatus(uint8_t status[2]) {
  return readTouchRegister(0x10, status, 2);
}

// Measures how long any bit in `holdMask` stays asserted in register 0x10
// byte 1, up to `maxMs`. Prefers natural RDY windows (event mode signals both
// touch and release) and falls back to gentle 250 ms polling so we never
// trigger the IQS323's force-comms lockup.
uint32_t measureTouchHold(uint8_t holdMask, uint32_t startedAt, uint32_t maxMs) {
  uint32_t lastPoll = millis();
  while (millis() - startedAt < maxMs) {
    delay(20);
    const bool rdy = digitalRead(kButton) == LOW;
    if (!rdy && millis() - lastPoll < 250) continue;
    uint8_t status[2] = {};
    lastPoll = millis();
    if (readTouchStatus(status) && !(status[1] & holdMask)) break;
  }
  return millis() - startedAt;
}

void handleTouchWake(bool touchOk, const uint8_t touchStatus[2],
                     uint32_t touchWakeMs) {
  bool left = touchOk && (touchStatus[1] & kTouchCh0Mask);
  bool middle = touchOk && (touchStatus[1] & kTouchCh1Mask);
  bool right = touchOk && (touchStatus[1] & kTouchCh2Mask);
  // If a brief tap already released during boot, fall back to proximity flags.
  if (touchOk && !(left || middle || right)) {
    left = touchStatus[1] & kTouchCh0ProxMask;
    middle = touchStatus[1] & kTouchCh1ProxMask;
    right = touchStatus[1] & kTouchCh2ProxMask;
  }
  Serial.printf("E1004 touch status: ok=%d s0=0x%02x s1=0x%02x (L=%d M=%d R=%d)\n",
                touchOk ? 1 : 0, touchStatus[0], touchStatus[1],
                left ? 1 : 0, middle ? 1 : 0, right ? 1 : 0);

  const size_t pages = reterm::pageCount();
  if (pages > 1 && left && !middle && !right) {
    const int count = int(pages);
    const int cur = reterm::shownPage() >= 0 ? reterm::shownPage() : 0;
    const int prev = (cur - 1 + count) % count;
    Serial.printf("E1004 touch LEFT: offline page %d -> %d\n", cur, prev);
    reterm::showPage(size_t(prev));
    g_suppressButtonWake = true;
    return;
  }
  if (pages > 1 && right && !middle && !left) {
    const int count = int(pages);
    const int cur = reterm::shownPage() >= 0 ? reterm::shownPage() : 0;
    const int next = (cur + 1) % count;
    Serial.printf("E1004 touch RIGHT: offline page %d -> %d\n", cur, next);
    reterm::showPage(size_t(next));
    g_suppressButtonWake = true;
    return;
  }

  // Middle pad (or any pad when no multi-page deck exists): classify by hold
  // duration.
  const uint8_t activeMask =
      touchOk ? uint8_t(touchStatus[1] & (kTouchCh0Mask | kTouchCh1Mask | kTouchCh2Mask))
              : 0;
  const uint32_t held =
      activeMask ? measureTouchHold(activeMask, touchWakeMs, 5000) : 0;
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

  Wire.begin(kTouchSda, kTouchScl);
  Wire.setClock(100000);
  pinMode(kButton, INPUT_PULLUP);

  // Sample the IQS323 right away on EXT0 wakes so brief taps are still latched.
  const uint32_t touchWakeMs = millis();
  uint8_t touchStatus[2] = {};
  bool touchOk = false;
  if (wakeCause == ESP_SLEEP_WAKEUP_EXT0) {
    touchOk = readTouchStatus(touchStatus);
  }

  Serial.begin(reterm::kImageBaud);
  // Only workbench tools after power-on/reset need the host to catch up.
  if (wakeCause == ESP_SLEEP_WAKEUP_UNDEFINED) delay(200);
  Serial.println("reterm E1004 custom color card: boot");

  reterm::begin(board);
  if (wakeCause == ESP_SLEEP_WAKEUP_EXT0) {
    handleTouchWake(touchOk, touchStatus, touchWakeMs);
  }
  reterm::run(board);
}

void loop() { delay(1000); }
