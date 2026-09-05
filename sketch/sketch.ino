// Minimal Phase 1 verification sketch: proves compile/upload/serial all work.
// Replace with the real test sketch once Phase 4 wires up test_spec.md.

void setup() {
  Serial.begin(115200);

  // ---- 测试脚手架（勿删）：等主机打开串口，保证 setup 的输出不会被错过 ----
  // TinyUSB 板上 (bool)Serial 表示主机是否已打开 CDC 端口（DTR 拉高）。
  // · 3 秒超时是必须的：没有它，板子一脱离主机就永远停在这里，功能上等于砖。
  // · 必须放在 setup 最开头。若放到被测代码之后，一旦初始化崩溃就永远等不到握手，
  //   而 panic backtrace 恰恰是最需要抓到的东西。
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 3000) delay(10);
  delay(50);
  // ---- 脚手架结束，以下是被测逻辑 ----

  Serial.println("BOOT_OK");
}

void loop() {
  Serial.println("alive");
  delay(1000);
}
