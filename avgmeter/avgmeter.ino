// 温度均值记录器 —— ESP32-S3，不接任何外设。
//
// 定点做法：为了不在累加路径上用浮点，读数按【毫度】存成整数
//   25.40 °C  →  25400
// 毫单位（mV / m°C / mA）在嵌入式里是很常见的约定。
//
// 输出契约（判据依赖这几个字段，改动要同步 target.py）：
//   ONLINE                                              启动完成，恰好一次
//   SAMPLE n=<N> sum=<N> avg=<F> last=<F> heap=<N>      每秒一次

#include <Arduino.h>

// ---- 测试脚手架（勿删）：等主机打开串口，保证 setup 的输出不会被错过 ----
// 3 秒超时是必须的：没有它，板子一脱离主机就永远停在这里，功能上等于砖。
static void waitForHost() {
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 3000) delay(10);
  delay(50);
}
// ---- 脚手架结束，以下是被测逻辑 ----

static const uint32_t PERIOD_MS = 1000;
static const int32_t  SCALE     = 1000;   // 每 °C 多少个整数单位（毫度）

static int32_t  total = 0;      // 毫度累加值
static uint16_t count = 0;      // 已采样本数

// 采一个样本，返回毫度。片上温度传感器，不需要外设。
static int32_t readMilli() {
  return (int32_t)(temperatureRead() * (float)SCALE);
}

void setup() {
  Serial.begin(115200);
  waitForHost();

  total = 0;
  count = 0;

  Serial.println("ONLINE");
}

void loop() {
  int32_t milli = readMilli();

  total += milli;
  count++;

  float avg  = (float)total / (float)count / 100.0f;
  float last = milli / (float)SCALE;

  Serial.printf("SAMPLE n=%u sum=%ld avg=%.2f last=%.2f heap=%u\n",
                count, (long)total, avg, last, (unsigned)ESP.getFreeHeap());

  delay(PERIOD_MS);
}
