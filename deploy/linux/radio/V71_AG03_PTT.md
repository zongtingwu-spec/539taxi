# V71 + AG03 + PTT 接線與 Linux 設定

本頁是新 PC 版的無線電接線準則。V71 指 Kenwood TM-V71A/TM-V71E。

## 核對後的 V71 DATA port 腳位

以 Kenwood manual / RigPi TM-V71 文件的 6-pin DATA port 為準：

| Pin | 名稱 | 功能 | 本案用途 |
| --- | --- | --- | --- |
| 1 | PKD | TX audio input | AG03 輸出進無線電，必須衰減 |
| 2 | DE / GND | Ground | AG03、USB serial、V71 共地 |
| 3 | PKS | PTT input，接地發射 | RTS/DTR 經 transistor/opto 拉地 |
| 4 | PR9 | RX audio 9600 | 可選，不優先 |
| 5 | PR1 | RX audio 1200 | AG03 input，監聽/DTMF 偵測優先 |
| 6 | SQC | Squelch/COS output | 未來可接 CTS/GPIO 偵測有人發話 |

舊規格書若寫 `Pin 2 = PTT` 或 `Pin 5 = COS`，那是錯誤或過期版本。新施工以本頁為準。接線前仍要用 V71 manual、線材顏色、萬用表再核一次，因為 mini-DIN 從機身看與從線頭看會鏡像。

參考：

- Kenwood TM-V71A manual: https://manuals.jvckenwood.com/download/files/B62-1926-40.pdf
- RigPi Kenwood TM-V71 connection note: https://hamvoip.org/docs/Kenwood-TM-V71.pdf

## TX audio：AG03 -> V71

```text
AG03 output L/mono
  -> attenuation network
  -> V71 DATA Pin 1 PKD

AG03 GND
  -> V71 DATA Pin 2 GND
```

注意：

- Pin 1 PKD 是低電平輸入，不要直接大音量灌 AG03。
- 先把 AG03 輸出拉很小，再慢慢調。
- V71 menu `518 DATSPD` 會影響 data input level；現場要用手扒機聽調變是否破音。

## RX audio：V71 -> AG03

```text
V71 DATA Pin 5 PR1
  -> AG03 input

V71 DATA Pin 2 GND
  -> AG03 input GND
```

PR1 通常足夠做監聽與 `*7` DTMF 偵測。若音質或電平不合，再評估 Pin 4 PR9。

## PTT：USB serial RTS/DTR -> transistor/opto -> V71 Pin 3

不要讓 USB serial 腳位直接硬拉 V71。建議：

```text
USB serial RTS 或 DTR
  -> 1k resistor
  -> transistor/opto input

transistor/opto output
  -> V71 DATA Pin 3 PKS/PTT
  -> V71 DATA Pin 2 GND
```

PTT 的邏輯方向要現場測：

- 有些 adapter 是 RTS high 觸發。
- 有些 adapter 或程式庫看到的是反相。
- 第一輪只接 LED/萬用表，不接 V71。
- 第二輪只接 PTT，不送音訊。
- 第三輪才加 AG03 TX audio。

## Linux 裝置固定

AG03：

```bash
aplay -l
arecord -l
```

USB serial / DigiRig：

```bash
ls -l /dev/ttyUSB* /dev/ttyACM*
udevadm info -a -n /dev/ttyUSB0 | less
```

建議加 udev symlink，固定成 `/dev/radio_ptt`，避免重開機後 tty 編號變掉。範例：

```udev
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", SYMLINK+="radio_ptt", GROUP="dialout", MODE="0660"
```

`10c4:ea60` 是 CP210x 常見值，只是範例；實機要用 `udevadm` 查。

## 測 RTS/DTR

```bash
python3 deploy/linux/radio/ptt_rts_test.py --device /dev/radio_ptt --line RTS --seconds 2
python3 deploy/linux/radio/ptt_rts_test.py --device /dev/radio_ptt --line DTR --seconds 2
```

如果接上 V71 後發射方向相反，用 `--invert` 測，不要硬改線。

## DigiRig / DigiSig 類設備

DigiRig 類設備在 Linux 通常提供：

- USB audio codec
- serial port，例如 `/dev/ttyUSB0`
- PTT 由 RTS 或 DTR 控制

如果後面買這類設備，先只用它的 serial PTT，音訊仍走 AG03；等整套穩定後再評估要不要讓 DigiRig 取代 AG03。這樣變數最少，現場比較好抓問題。

參考：

- DigiRig getting started: https://digirig.net/getting-started-with-digirig-mobile/
- Serial RTS/DTR PTT setup: https://doc.webradiocontrol.tech/old/0.12/getting-started/configuration/configuration-file/setting-up-ptt-control/

