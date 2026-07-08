# HT813 + Asterisk 檢查表

新 PC 會重新接一顆新的 Grandstream HT813。設定方向應和目前線上那顆一致，但正式前要逐項拍照/抄值，不能只靠記憶。

## 網路

- HT813 用固定 IP 或 DHCP reservation。
- Asterisk PC 與 HT813 在同一 LAN。
- Asterisk `pjsip.conf` 的 `identify match=` 要填 HT813 實際 IP。
- 若 IP 會變，先不要上正式。

## HT813 FXO Port

目的：市話 LINE 孔進來，轉成 SIP 到 Asterisk。

要確認：

- SIP Server：新 PC LAN IP
- SIP User ID / Auth ID：`ht813` 或依正式 pjsip 設定
- Preferred codec：PCMU / G.711 u-law
- DTMF：RFC2833 / Auto，依現場測到能傳 `*7` 為準
- PSTN to VoIP：來電導到 Asterisk `incoming-pstn`
- Caller ID Scheme：台灣市話實測為準，若漏碼，程式端已有尾碼回填補救
- Unconditional Call Forward / PSTN fallback：不要在 HT813 上亂開，電話備援交給老闆/電信端處理

## Asterisk

初始檔案可從現有 `sip_asterisk/pjsip.conf.sample` 與 `extensions.conf.sample` 轉正式版。

基本檢查：

```bash
sudo asterisk -rx "pjsip show endpoints"
sudo asterisk -rx "pjsip show contacts"
sudo asterisk -rx "dialplan show incoming-pstn"
sudo asterisk -rx "module show like audiosocket"
```

## 測試順序

1. SIP 軟體電話註冊到 Asterisk，撥測試分機。
2. `asterisk_handler.py` 單獨跑，確認 AudioSocket 能接到音訊。
3. HT813 FXO 接進 Asterisk，先不接正式市話。
4. 接正式市話測進線。
5. 確認 `CALLERID(num)` 進 DB。
6. 確認錄音檔產生。
7. 確認 AI 建單、班長首頁/溢單池邏輯。
8. 確認 `*7` 接/掛電話。

## 切換前必看

- 新 PC app `/health` 正常。
- `taxi.service` 正常。
- `asterisk.service` 正常。
- `taxi-asterisk-handler.service` 正常。
- HT813 來源 IP 穩定。
- 打三通測試電話，三通都有 caller ID、錄音、建單紀錄。

