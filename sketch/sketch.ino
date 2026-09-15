// ESP32-S3 调试闭环的被测固件。
//
// 设计目标：给 bug 注入评测提供【可复现】的故障面，且完全不依赖外设。
//   · 有真实计算逻辑（滑动窗口统计）→ 有地方注入空指针/越界/栈溢出
//   · 输出可判定的数值（avg/min/max）→ test_spec 的数值范围判定能用上
//   · 数据源用片上温度传感器 + 计数器 → 不接任何外设，读数稳定可复现
//
// 输出契约（test_spec.md 依赖这些，改动要同步）：
//   BOOT_OK                       启动完成，恰好一次
//   STATS n=<N> avg=<F> min=<F> max=<F>   每秒一次的窗口统计

#include <Arduino.h>

// ---- 测试脚手架（勿删）：等主机打开串口，保证 setup 的输出不会被错过 ----
// TinyUSB 板上 (bool)Serial 表示主机是否已打开 CDC 端口（DTR 拉高）。
// 3 秒超时是必须的：没有它，板子一脱离主机就永远停在这里，功能上等于砖。
// 必须放在 setup 最开头——放到被测代码之后，一旦初始化崩溃就永远等不到握手，
// 而 panic backtrace 恰恰是最需要抓到的东西。
static void waitForHost() {
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 3000) delay(10);
  delay(50);
}
// ---- 脚手架结束，以下是被测逻辑 ----

static const int WINDOW = 8;      // 滑动窗口大小
static float samples[WINDOW];     // 环形缓冲
static int   head = 0;            // 写入位置
static int   filled = 0;          // 已填充数量

// 采一个样本。片上温度传感器，不需要外设。
static float readSample() {
  return temperatureRead();
}

// 写入滑动窗口。
static void push(float v) {
  samples[head] = v;
  head = (head + 1) % WINDOW;     // 取模保证不越界
  if (filled < WINDOW) filled++;
}

// 统计当前窗口。filled==0 时不应被调用（调用方保证）。
static void stats(float *avg, float *lo, float *hi) {
  float sum = samples[0], mn = samples[0], mx = samples[0];
  for (int i = 1; i < filled; i++) {
    sum += samples[i];
    if (samples[i] < mn) mn = samples[i];
    if (samples[i] > mx) mx = samples[i];
  }
  *avg = sum / filled;
  *lo = mn;
  *hi = mx;
}

void setup() {
  Serial.begin(115200);
  waitForHost();

  for (int i = 0; i < WINDOW; i++) samples[i] = 0.0f;
  head = 0;
  filled = 0;

  Serial.println("BOOT_OK");
}

void loop() {
  push(readSample());

  if (filled > 0) {
    float avg, lo, hi;
    stats(&avg, &lo, &hi);
    Serial.printf("STATS n=%d avg=%.2f min=%.2f max=%.2f\n", filled, avg, lo, hi);
  }
  delay(1000);
}
