# Windows BLEペアリング専用

WSLもWindows標準Bluetoothスタックも使わず、Windows PCをMuseアプリと
BLEペアリングします。

![仕組み](windows-ble-pairing-mechanism-v11.png)

これはペアリング入口だけの道具です。作るのは接続情報一式です。

- `identity.json`
- `pairing.json`
- `sdk_token`

通常運用は別のプログラムです。出来上がった一式をそちらへコピーして
ください。Bluetoothドングルが必要なのはペアリング中だけです。

ペアリングのロジックはLinux SDKのものです。替えているのはBLE転送部分
だけです。[Bumble](https://github.com/google/bumble)というPython製
Bluetoothスタックが、USB BluetoothドングルをHCIで直接駆動します。
そのため、広告名もATT MTUもWindowsではなく、このプログラムのものに
なります。

これは非公式のコミュニティ製ツールです。Metaが作成、推奨、サポート
するものではありません。

## 確認済み

- Windows PC
- `py` ランチャー経由のPython 3.15
- CSR8510 Bluetoothドングル、`0a12:0001`
- Bumble 0.0.236（`requirements.txt`で固定）
- 2026-12-26にMuseアプリとのペアリング完了

他のドングルでも動く可能性はありますが、ここでは未確認です。Bumbleは
alpha版のため、バージョンを固定しています。

## 手順

### 1. ドングルをWindows標準Bluetoothスタックから切り離す

[Zadig](https://zadig.akeo.ie/)を起動し、**Options → List All Devices**
を選びます。対象ドングルを選択し、表示名だけを信用せずUSB IDを確認
してください。**WinUSB**を選んで **Replace Driver** を押します。

![List All DevicesとAdvanced Modeにチェックが入ったZadigのOptions](windows-ble-pairing-zadig-options-v1.png)

![USB ID 0A12 0001のCSR8510 A10を表示したZadig](windows-ble-pairing-zadig-device-v6.png)

USB IDの左がVID、右がPIDです。2枚目は変換後に撮ったため、左右とも
WinUSBで、ボタンはReinstall Driverになっています。変換前は右側で
WinUSBを選んでReplace Driverを押してください。

デバイスマネージャーのBluetooth一覧からそのドングルが消えれば、
割り当てが効いています。

ドングルが2個あれば、普段使いの方はWindows標準Bluetoothスタックに
残り、対象ドングルだけが切り離されます。1個だけでも仕組みは同じです。
ドライバを戻すまで、そのドングルはWindowsのBluetoothアダプタとしては
使えなくなります。

### 2. インストールしてSDKトークンを置く

このフォルダでPowerShellを開き、次を実行します。

```powershell
py -m pip install -r requirements.txt
mkdir state-pairing
```

`state-pairing` の中に、ファイル名が `sdk_token` のファイルを作ります。
拡張子はありません。`sdk_token.txt` にならないよう注意してください。

中身は、gadgets.muse.aiで取得した自分のSDKトークンだけを1行です。

```text
<your sdk_token>
```

JSONでも `sdk_token=...` でもありません。引用符も付けません。

`state-pairing`、`sdk_token`、`pairing.json`、`identity.json` は
Gitへcommitしないでください。

### 3. ペアリングする

```powershell
py pair_bumble.py usb:0a12:0001
```

`0a12:0001` の部分は、使うドングルのVID:PIDに替えてください。

最初に、ドングル、保存先、SDKトークンの有無、デバイス名、node IDが
表示されます。**Enter**で広告開始、**Ctrl+C**で中止です。

次にMuseアプリで表示された `MuseGadgetXXXXXX` を選んで確認します。
物理ボタンはありません。Wi-Fiの所では **Use current connection** を
選んでください。PCのネットワーク設定は変更されず、Wi-Fi欄は無視
されます。

成功すると、ファイルを読み戻し、接続情報一式がどこに出来たかを表示
します。

## コマンド

```text
py pair_bumble.py usb:VID:PID [--state-dir PATH] [--timeout SECONDS] [--verbose]
```

| 引数 | 意味 | 省略時 |
| --- | --- | --- |
| `usb:VID:PID` | 必須。対象Bluetoothドングル。 | 起動しない |
| `--state-dir PATH` | `sdk_token` を置くフォルダ。`identity.json` と `pairing.json` もここへ保存。 | `pair_bumble.py` と同じ場所の `state-pairing` |
| `--timeout SECONDS` | ペアリング受付時間（秒）。 | `600` |
| `--verbose` | BumbleのDEBUGログを表示。 | 通常ログだけ |

`usb:0` は、Bumbleが最初に見つけたドングルを開きます。普段使いの無線を
掴む可能性があるため、`usb:VID:PID` の指定を勧めます。

### 別の接続情報一式を作る

既存の `pairing.json` は上書きしません。別の一式を作る時は、新しい
保存先を用意し、そこへ `sdk_token` を置きます。

```powershell
mkdir state-pairing2
# state-pairing2\sdk_token へSDKトークンを置く
py pair_bumble.py usb:0a12:0001 --state-dir .\state-pairing2
```

## 戻し方

変換後のドングルは、デバイスマネージャーのBluetooth側にはいません。
**ユニバーサル シリアル バス デバイス**側を探してください。

1. そこでドングルを右クリックし、**デバイスのアンインストール**を選びます。
2. **このデバイスのドライバーを削除しようとしました**にチェックして
   アンインストールします。
3. **操作 → ハードウェア変更のスキャン**を実行するか、抜き差しします。

Windowsが標準Bluetoothドライバを入れ直し、ドングルはBluetooth一覧へ
戻ります。ドライバー削除のチェックを入れないとWinUSB割り当てが残り、
ユニバーサル シリアル バス デバイスとして戻ってきます。

## ライセンス

Apache License 2.0。`LICENSE` を参照してください。
