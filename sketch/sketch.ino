// Minimal Phase 1 verification sketch: proves compile/upload/serial all work.
// Replace with the real test sketch once Phase 4 wires up test_spec.md.

void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("BOOT_OK");
}

void loop() {
  Serial.println("alive");
  delay(1000);
}
