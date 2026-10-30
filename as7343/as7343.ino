// AS7343 14 通道光谱传感器的上板验证固件（v2）。
//
// 台面接线（用户声明，不是推断）：
//   · I2C   SDA = IO8，SCL = IO9
//   · 供电  IO33 = 固态继电器控制脚，HIGH 才给 AS7343 那一路上电
//   · 地址  0x39
//
// 输出契约（judge 依赖这些，改动要同步改 target.AS7343）：
//   I2C addr=0x39 found=<yes|no>                              启动时一次
//   AS7343 begin=<ok|fail> powerOn=<ok|fail> smux=<ok|fail> specEn=<ok|fail>
//   BOOT_OK                                                   启动完成，恰好一次
//   SPEC n=<通道数> max=<n> min=<n> spread=<n> jitter=<n> nonzero=<n>   每轮一行
//
// 【v1 错在哪 —— 两条，都是我自己的】
//
// ① 四个会失败的调用，v1 只观测了两个。
//    v1 的契约里只有 begin= 和 smux=，powerOn() 和 enableSpectralMeasurement()
//    的返回值【直接丢掉】。于是它们中任何一个失败，串口上一个字都不会提，
//    症状只剩下读不出数。被测项目 Starved_Power_Data_Logger 的 main.cpp 四个
//    逐个查、各有专门的失败打印 —— 这版抄它。
//    「判据要能把失败归因」是这个项目反复讲的事，v1 自己没做到。
//
// ② 判别式建立在一个项目并不需要的能力上。
//    v1 用「点亮 LED 后读数上升」做判别式，但 AS7343 不带片上光源，
//    LED 是 LDR 引脚上的外部可选器件；而且被测项目从头到尾【没用过 LED】，
//    它就是读环境光。拿一个项目不依赖的能力当判据，测的不是真实路径。
//
// 【这版的判别式：spread 和 jitter，都不需要 LED】
//   · spread = 本轮 18 个通道的极差。真实光谱各通道响应不同，不可能全相等；
//     寄存器里读出一串填充常数则是平的。
//   · jitter = 最近 8 轮 max 的极差。真实积分每轮都有噪声；
//     冻结的寄存器、或者顶在量程上限的饱和读数，都是一个 bit 都不动。
//   两条合起来覆盖「数据没更新」和「饱和」两种假阳性，而这正是
//   v1 跑出来的 dark=lit=999 恒定不变的那个形态。
//
// 【故意不 halt】
// 官方例子在 begin() 失败时 while(1) 死循环。那样串口一个字都没有，
// judge 只会判成「串口输出为空」，把「传感器没上电」和「固件没跑起来」
// 糊成同一个现象。失败也要每轮打印，让失败【可归因】。

#include <Arduino.h>
#include <Wire.h>
#include <SparkFun_AS7343.h>

// ---- 测试脚手架（勿删）：等主机打开串口，保证 setup 的输出不会被错过 ----
// TinyUSB 板上 (bool)Serial 表示主机是否已打开 CDC 端口（DTR 拉高）。
// 3 秒超时是必须的：没有它，板子一脱离主机就永远停在这里，功能上等于砖。
static void waitForHost() {
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 3000) delay(10);
  delay(50);
}
// ---- 脚手架结束，以下是被测逻辑 ----

static const int PIN_SSR = 33;    // 固态继电器控制脚，HIGH = 给 AS7343 供电
static const int PIN_SDA = 8;
static const int PIN_SCL = 9;
static const uint8_t AS7343_ADDR = 0x39;

SfeAS7343ArdI2C sensor;
uint16_t chans[ksfAS7343NumChannels];

// jitter 的滑动窗口。8 轮够看出「在动」还是「一个 bit 都不动」。
static const int WIN = 8;
static uint16_t hist[WIN];
static int histHead = 0, histFilled = 0;

// 不调 sensor.reset()：被测项目的 main.cpp 没有这一步，这版对齐它。
// v1 调了，而 v1 冷上电后出现 n=0 —— 不确定是否相关，但既然目的是
// 「测项目真实依赖的那条路径」，就不该引入项目没有的调用。
static bool okBegin = false, okPower = false, okSmux = false, okSpec = false;

// I2C 层探测：不经过库，直接问总线上有没有人应答这个地址。
// 这一步把「传感器没上电/没焊上」和「库用法不对」分开 —— 没有它，
// begin() 返回 false 时两种原因混在一起，没法归因。
static bool i2cProbe(uint8_t addr) {
  Wire.beginTransmission(addr);
  return Wire.endTransmission() == 0;
}

void setup() {
  Serial.begin(115200);
  waitForHost();

  pinMode(PIN_SSR, OUTPUT);
  digitalWrite(PIN_SSR, HIGH);
  delay(500);                      // 等轨建立 + 传感器上电复位

  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(100000);           // 和被测项目显式写的一致（核心默认也是这个值）

  bool found = i2cProbe(AS7343_ADDR);
  Serial.printf("I2C addr=0x%02X found=%s\n", AS7343_ADDR, found ? "yes" : "no");

  // ★ 四个调用逐个查返回值 —— v1 漏掉中间两个，正是这次归因不了的原因。
  okBegin = sensor.begin(AS7343_ADDR, Wire);
  if (okBegin) okPower = sensor.powerOn();
  if (okPower) okSmux  = sensor.setAutoSmux(AUTOSMUX_18_CHANNELS);
  if (okSmux)  okSpec  = sensor.enableSpectralMeasurement();

  Serial.printf("AS7343 begin=%s powerOn=%s smux=%s specEn=%s\n",
                okBegin ? "ok" : "fail", okPower ? "ok" : "fail",
                okSmux  ? "ok" : "fail", okSpec  ? "ok" : "fail");

  Serial.println("BOOT_OK");
}

void loop() {
  int n = 0, nonzero = 0;
  uint16_t mx = 0, mn = 0xFFFF;

  if (sensor.readSpectraDataFromSensor()) {
    n = sensor.getData(chans);
    for (int i = 0; i < n; i++) {
      if (chans[i] > mx) mx = chans[i];
      if (chans[i] < mn) mn = chans[i];
      if (chans[i] > 0) nonzero++;
    }
  }
  if (n == 0) mn = 0;              // 没读到：min 不留 0xFFFF 那个哨兵值

  hist[histHead] = mx;
  histHead = (histHead + 1) % WIN;
  if (histFilled < WIN) histFilled++;
  uint16_t hi = hist[0], lo = hist[0];
  for (int i = 1; i < histFilled; i++) {
    if (hist[i] > hi) hi = hist[i];
    if (hist[i] < lo) lo = hist[i];
  }

  Serial.printf("SPEC n=%d max=%u min=%u spread=%d jitter=%d nonzero=%d\n",
                n, mx, mn, (int)mx - (int)mn, (int)hi - (int)lo, nonzero);
  delay(700);
}
