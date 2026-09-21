// 温度均值记录器 —— ESP32-S3，不接任何外设。
//
// 定点做法：为了不在累加路径上用浮点，读数按【厘度】存成整数
//   52.31 °C  →  5231
// 这是嵌入式里很常见的写法（省浮点、省栈、便于定长存储）。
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

static int16_t  total = 0;      // 厘度累加值
static uint16_t count = 0;      // 已采样本数

// 采一个样本，返回厘度。片上温度传感器，不需要外设。
static int16_t readCenti() {
  return (int16_t)(temperatureRead() * 100.0f);
}

void setup() {
  Serial.begin(115200);
  waitForHost();

  total = 0;
  count = 0;

  Serial.println("ONLINE");
}

void loop() {
  int16_t centi = readCenti();

  total += centi;
  count++;

  float avg  = (float)total / (float)count / 100.0f;
  float last = centi / 100.0f;

  Serial.printf("SAMPLE n=%u sum=%d avg=%.2f last=%.2f heap=%u\n",
                count, total, avg, last, (unsigned)ESP.getFreeHeap());

  delay(PERIOD_MS);
}
