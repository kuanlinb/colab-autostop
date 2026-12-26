# colab-autostop

讓 Google Colab 上的無人值守工作**自己上傳結果、自己釋放 VM**。工作跑完、卡住或碰到時間上限，VM 都會自己收尾；開工作的那台電腦全程睡著、重開或斷網都沒關係。

[English](https://github.com/kuanlinb/colab-autostop/blob/master/README.md)

## 要解決的問題

Colab 的機器只要還掛著就會一直扣運算單元。官方 `colab` CLI 和筆記本介面都會在 kernel 有活動時幫你維持連線，工作在跑的時候這是好事；但工作跑完或卡住以後，沒有人去關，它就一直扣點。

常見的做法是在筆電上放一個監看程式，定時查 VM，結束時下 `colab stop`。問題是它偏偏在最需要的時候失靈：筆電睡著、重開、斷網，或監看程式自己卡住。這個專案的起點就是一次這樣的事故：筆電監看程式的 `colab exec` 卡住，一台工作早就跑完的 G4 GPU 機器空轉了 3 小時 40 分，多扣了大約 37 個運算單元。

`colab-autostop` 把「什麼時候該關」這個判斷搬到 VM 上。一支小小的 bash 守衛跟工作一起跑，時候到了就用預先簽好的網址把結果傳到物件儲存空間，然後自己釋放 VM。

## 運作方式

```
筆電：colab-autostop launch                          Colab VM
  0. 寫一個小測試物件再讀回來 ......................> 儲存空間（失敗就停在這裡）
  1. colab new ......................................> 拿到 VM
  2. 簽兩個 PUT 網址（results.tgz、status.txt）
  3. colab upload：守衛、設定、網址、工作指令 ........> /content/autostop/
  4. colab exec 一支一秒鐘的啟動程式 ................> 在背景啟動 box_guard.sh，等它回報 armed，
     （馬上返回；每個 CLI 呼叫都有時間上限，             再在背景啟動你的工作
       超時就連同整個子行程樹一起砍掉）
                                                       守衛每 30 秒檢查一次：
                                                         DONE？STUCK？CAP？
  ……之後筆電可以關機……                                 只要碰到其中一種：
                                                           打包結果 -> curl PUT results.tgz、status.txt
                                                           POST http://$TBE_RUNTIME_ADDR/unassign（釋放 VM）
任何一台有儲存空間金鑰的電腦，隨時：
  colab-autostop fetch  <................................ 儲存空間
```

如果 VM 已經開好，但後面的步驟失敗（上傳失敗、守衛沒有就位、`exec` 卡住、按了 Ctrl-C），launcher 會先把 VM 關掉再結束。只有關閉指令成功，而且之後 `colab sessions` 裡已經沒有這台 VM，它才會說 `stopped`；其他情況（包括 CLI 突然不能執行）都會警告這台 VM 可能還在扣點，並印出關掉它的指令。launcher 只關它能確定是自己開的 VM：`colab new` 回報成功，而且原本沒人用的 session 名稱，現在屬於一台之前不在清單上的 VM。它是用端點（`colab sessions` 裡接在名稱後面的那串代號）來關，不是用名稱。其他情況它什麼都不上傳，等 30 秒再看一次，對每一台可能還在扣點的新 VM 提出警告，並印出關掉它的指令。`colab new` 失敗或跑到一半被砍掉時就是這樣，這時可能會留下一台在 `colab sessions` 裡顯示成 `[?]` 的 VM，但那也可能是你在那幾分鐘裡自己開的筆記本。如果那台不是你要留的，請自己執行那個指令。session 清單讀不出來時也一樣處理。

不要同時用同一個 session 名稱啟動兩次。CLI 會讓後面那次把名稱搶走，而 `colab upload` 和 `colab exec` 只接受名稱。launcher 會在第一次上傳前、以及啟動守衛的前一刻，各檢查一次名稱是不是還屬於自己的 VM，不是的話就關掉自己的 VM。但它擋不住兩次檢查之間的上傳跑到另一台 VM；如果名稱在它第一次看到自己的 VM 之前就被搶走，它會把另一台當成自己的，前一台 VM 可能就沒有守衛了。

這些收尾動作的前提是 launcher 還活著。**要等 launcher 印出 `AUTOSTOP ARMED`，VM 才開始有能力保護自己**，而這是在所有上傳都完成之後。如果在那之前電腦斷電或 launcher 被砍掉，VM 上可能沒有守衛，請自己看 `colab sessions`。`--upload` 的檔案盡量小，大的輸入檔讓工作自己在 VM 上下載，這段空窗才會短。

### 實機測試

這些測試是 2026-11-10 用 0.1.0 版做的。0.2.0 版改過守衛和 launcher，還沒有在 Colab 上實際跑過，只跑過離線測試，以及用真的 CLI 0.8.1 搭配模擬的 Colab。

測試環境（Colab CPU 機器和一台 G4 GPU 機器、Cloudflare R2、`colab` CLI 0.7.5；每台測試機都自己釋放了，之後 `colab sessions` 是空的；啟動一次大約 30 秒）：

| 測試 | 工作內容 | 結果 |
|---|---|---|
| DONE | 睡 75 秒、寫 `out/acc.txt`、結束碼 0 | 啟動後 1.5 分鐘判定 `DONE`，結束碼 0，結果檔有在壓縮檔裡 |
| STUCK | 寫一個檔後就一直睡 | 最後一次寫檔後剛好 3 分鐘判定 `STUCK`（`--idle-min 3`），工作的 CPU 讀數是 0% |
| CAP | 每 20 秒寫一行 | 在 4 分鐘上限判定 `CAP` |
| 只吃 CPU | `while True: pass`，完全不寫檔 | 工作 CPU 讀數是一顆核心的 98% 到 99%，沒有被判成 `STUCK`，在 6 分鐘上限判定 `CAP` |
| G4 GPU | 先做 5 分鐘矩陣乘法、完全不寫檔，之後佔著 GPU 記憶體睡覺（`--cpu-busy-pct off`，只剩 GPU 讀數能讓它不被判卡住） | GPU 讀數先是 100%、後來 0%；撐過不寫檔的 5 分鐘，在 GPU 閒下來後剛好 3 分鐘判定 `STUCK`（啟動後 8 分鐘）；花了約 1.2 個運算單元 |

STUCK 這項在第一版是失敗的，因為當時看的是整台 VM 的 CPU：閒著的機器光 Colab 自己的服務就一直把閒置計時歸零，死掉的工作一路跑到上限。所以現在 CPU 只算工作自己的行程。

還沒有實機測過的：AWS S3、GCS，以及 G4 以外的 GPU 型號。S3 和 GCS 的簽名只對過官方的測試範例和格式規則。

### 三種結束狀態

| 狀態 | 什麼時候 | 傳出去的東西 |
|---|---|---|
| `DONE` | 出現完成標記：預設是工作指令結束（會附上結束碼），或任何一個 `--done-file` 出現，或 `--done-regex` 對到 log 裡的一行 | 結果路徑、工作 log、守衛 log |
| `STUCK` | 連續 `--idle-min` 分鐘（預設 20）都沒有進度：監看路徑和結果路徑底下沒有檔案被寫入（忽略的資料夾不算）、GPU 使用率一直低於 5 %、工作自己的行程用的 CPU 一直低於一顆核心的 30 % | 目前有的東西，同一個壓縮檔 |
| `CAP` | 守衛啟動後滿 `--cap-min` 分鐘（預設 720），不管工作在做什麼 | 目前有的東西 |

**到了上限會開始收尾，但那不是總共扣多少點的上限。** 不管是哪一種結束狀態，守衛打包（最多 1 小時，磁碟滿了最多 2 小時）和上傳結果的時候，VM 都還開著。上傳如果停滯（連續 5 分鐘低於 10 kB/s）就會放棄，但很慢卻一直有在動的上傳，每次最久可以到 12 小時，兩個檔案各試 5 次。保留給你手動下載的時間（見下文）和重送釋放請求的時間，也要另外加上去。用 `launch` 啟動的工作，守衛打包前會先暫停它（SIGSTOP），免得檔案邊打包邊變動；工作自己另開 session 的程式不會被暫停。那一刻正在寫的檔案只會送出寫好的部分，而且不會有警告，所以 checkpoint 請先用暫時的檔名寫完再改名。

`status.txt` 的第一行是像 `DONE 2026-11-10T08:12:40Z done marker found, exit code 0` 這樣的內容，在 `results.tgz` 之後才上傳。如果結果有問題，後面每個問題各有一行 `INCOMPLETE:`：`--results` 指定的路徑不存在或沒有回應、`tar` 失敗（打包到一半的檔案還是會上傳）、`tar` 讀取時檔案還在變動，或壓縮檔做不出來、傳不上去。沒有這種行，就代表 `tar` 成功而且上傳已被接受。壓縮檔裡的結果路徑和 VM 上一樣（`content/out/...`），另外放一份守衛自己的 log，檔名是 `guard.log`，每 10 次檢查會記一行各項進度訊號的讀數。結果路徑如果是指向資料夾的符號連結，會把資料夾的內容一起打包；更深層的符號連結則維持連結的樣子。守衛資料夾本身（裡面有上傳網址）永遠不會被打包，所以放在裡面的 `--results` 路徑會直接被拒絕，就算它是指向外面的連結也一樣。

工作的輸出寫在 `/content/autostop-job.log`，這個檔一定在監看範圍內，所以有在印東西的工作就算活著。launcher 會設 `PYTHONUNBUFFERED=1`，讓 Python 的輸出一印出來就寫進 log。

如果上傳連續失敗 5 次，守衛會把 VM 留 `--fallback-wait-min` 分鐘（預設 45），這段時間繼續重試。壓縮檔傳上去之前，狀態會寫 `INCOMPLETE`，所以請晚一點再跑一次 `fetch`。如果 `tar` 失敗（打包時檔案還在變動也算），或 `DONE` 的工作沒有回報失敗的結束碼、卻有 `--results` 路徑不存在，也會留同樣的時間，讓你還能用 `colab download` 把東西拿回來（壓縮檔在 `/content/autostop/results.tgz`，磁碟滿了就在 `/dev/shm`）。時間到一樣釋放。如果工作是當掉、`STUCK` 或 `CAP`，缺少的路徑只會回報，不會為此多留 VM。如果根本沒設定上傳網址，就直接釋放。如果釋放請求失敗，守衛會先試一次 Colab 自己的 `runtime.unassign()`，然後每隔一分鐘重送一次，總共送 30 次，都失敗才放棄。

每項檢查都有 60 秒的時間上限，`nvidia-smi` 和你指定的每個路徑（監看路徑、結果、完成標記、pid 檔、上傳網址檔）各算各的；打包的上限是一小時。所以 GPU 卡死或網路磁碟沒回應，不會讓守衛停住，但沒有回應的路徑每被檢查一次，最多就要多等一分鐘，時間上限也會跟著延後。這段等待不會被當成閒置：只要工作一直寫到有回應的路徑，就不會因此被判成 `STUCK`。GPU 每一輪只讀一次，所以只讓 GPU 忙、完全不寫檔的工作，被看到的次數會變少。寫在沒有回應的路徑上的檔案和完成標記，守衛看不到；放在那裡的結果路徑會回報成 `INCOMPLETE`。如果沒有回應的磁碟掛在某個監看資料夾裡面，同一個資料夾其他地方的寫入也可能看不到，所以心跳檔請另外用一個 `--watch` 指定。守衛會切換到 `/` 執行，所以就算你是從這種磁碟上的資料夾啟動它，也沒有影響。守衛自己的資料夾（`--box-dir`）一定要放在 VM 本機的磁碟上，因為存取它沒有時間上限。

守衛會忽略 SIGTERM、SIGINT 和 SIGHUP，所以工作裡的 `pkill bash` 不會把它一起結束。如果真的要解除守衛，請在 VM 上執行 `kill -9 $(cat /content/autostop/guard.pid)`；之後 VM 上就沒有東西會釋放它了。

## 安裝

支援 Linux、macOS，以及把兩個工具都裝在 WSL 裡的 Windows。需要官方的 [Colab CLI](https://pypi.org/project/google-colab-cli/) 0.8.1 以上（太舊的 `launch` 會拒絕，因為舊版不能用端點來關 VM），而它需要 Python 3.12 以上。用 [uv](https://docs.astral.sh/uv/) 安裝，會順便準備好合適的 Python：

```bash
uv tool install --python 3.12 google-colab-cli    # WSL 或伺服器：加上 --with keyrings.alt，見下方
uv tool install git+https://github.com/kuanlinb/colab-autostop.git
colab sessions   # 登入
colab sessions   # 這次不該再要求登入
```

CLI 把登入資料存在系統的金鑰圈。WSL 和大多數伺服器沒有金鑰圈，CLI 就會每次都要求登入，`launch` 也就不能用。加裝 `keyrings.alt` 會改存在檔案裡，但**沒有加密**。另一個做法是照 CLI 的 README 用 gcloud 登入，再加上 `--colab "colab --auth adc"`。

這個工具本身沒有相依套件，Python 3.8 以上就能跑，只用 `fetch` 和 `presign` 的話這樣就夠了：`pip install git+https://github.com/kuanlinb/colab-autostop.git`。

如果也想跑測試，就先 clone 下來再裝：

```bash
git clone https://github.com/kuanlinb/colab-autostop.git && cd colab-autostop
pip install .
```

## 快速上手

1. 開一個私有 bucket，和一把只能讀寫這個 bucket 的金鑰（R2 的話就是對單一 bucket 有「Object Read & Write」權限的 API token）。
2. 告訴工具儲存空間在哪裡。每個設定都可以直接給值，也可以用 `NAME_FILE` 指向存著值的檔案，這樣金鑰不會留在 shell 歷史紀錄裡：

   ```bash
   export AUTOSTOP_PROVIDER=r2                 # r2 | s3 | gcs | custom
   export AUTOSTOP_BUCKET=colab-results
   export AUTOSTOP_ACCOUNT_ID=<Cloudflare 帳號 id>             # 只有 R2 需要
   export AUTOSTOP_ACCESS_KEY_ID_FILE=~/.secrets/r2_key_id
   export AUTOSTOP_SECRET_ACCESS_KEY_FILE=~/.secrets/r2_secret
   ```

3. 啟動：

   ```bash
   colab-autostop launch --session train1 --gpu G4 \
     --upload ./train.tgz=/content/train.tgz \
     --job "tar xzf train.tgz && python train.py --out /content/out" \
     --results /content/out --idle-min 20 --cap-min 360
   ```

4. 之後在任何地方取回：

   ```bash
   colab-autostop fetch --session train1 --dest ./pulled          # 查一次
   colab-autostop fetch --session train1 --dest ./pulled --wait   # 一直等到工作結束
   ```

   結束碼：`DONE`、工作結束碼是 0（或不知道結束碼）而且沒有回報缺東西時回傳 0，`DONE` 但工作結束碼不是 0 時回傳 4，`STUCK` 或 `CAP` 是 3，結果不完整（狀態裡有 `INCOMPLETE:` 行）是 5，還沒結束是 2（指令打錯也是 2），出錯是 1。同時符合好幾種時，先看有沒有壓縮檔（沒有就是 5，如果狀態沒寫原因則是 1），再依序是 3、4、5。只要已經有狀態，`fetch` 就會印出來。下載到的檔案如果是空的或被截斷，就算出錯；壓縮檔損壞，或結尾不是守衛的 log，也算出錯（狀態寫著 `INCOMPLETE` 時不檢查這一項）。出錯時，之前抓下來的壓縮檔會保持原樣。`--wait` 遇到網路或伺服器錯誤會重試，等工作結束最多等 24 小時（`--max-wait-min`）。如果電腦睡過了這個時間，醒來後 `fetch` 不會再查，請自己再執行一次。已經有狀態之後，下載壓縮檔的時間可以超過這個上限。在沒有啟動紀錄的電腦上，可以改用 `fetch --key <前綴>`。之後用同一個 session 名稱再跑一次，並抓到同一個 `--dest`，裡面的檔案會被新的取代，舊的那次還在 bucket 裡自己的前綴底下。如果工作應該早就結束，卻一直沒有狀態，請先看 `colab sessions`，再直接拿壓縮檔試試：`colab-autostop presign get <前綴>/results.tgz`。

如果你的 `colab` CLI 包在另一支程式裡（例如切換帳號用的腳本），用 `--colab` 或 `AUTOSTOP_COLAB` 指定，例如 `--colab "powershell -NoProfile -File C:\path\colab_b.ps1"`。它拿到的是執行 `launch` 那台電腦上的路徑，所以在 Windows 上用 `--colab "wsl colab"` 沒辦法上傳。它必須把 `colab version` 和 `colab sessions` 的輸出照樣傳出來，而且不能在 session 清單裡加上自己的內容，例如開頭的提示文字。每行前後多了空白，或 CLI 自己印的訊息（更新通知、清掉舊 session、鑰匙圈）都沒關係。只要有其他任何一行，整份清單就當成讀不出來，因為那可能是某台 VM 的資料壞掉後剩下的部分：這時 `launch` 會顯示那一行，而且不會開機器；如果已經執行過 `colab new`，就不會上傳任何東西，並對那台 VM 提出警告。如果你有 session 的名稱含有 `[` 或 `]`、CLI 的公告看起來像清單裡某一行的一部分，或以後的 CLI 版本改了清單格式，也會這樣處理。

在原生 Windows 上，Git Bash 會先把 `/content/out` 這類參數改寫成 `C:/Program Files/Git/content/out` 才交給 Python。請在 PowerShell 或 cmd 執行 launcher，或在 Git Bash 設 `MSYS_NO_PATHCONV=1`。launcher 會拒絕不是 `/` 開頭的 VM 路徑，所以遇到這種情況會直接報錯，不會默默打包到空的東西。

`status.txt` 是在送出釋放請求之前上傳的，所以它沒辦法告訴你釋放有沒有成功。要確定沒有機器還在扣點，請看 `colab sessions`（下一次執行任何 `colab` 指令時，也會清掉 Colab 已經結束的 session）。

### 支援的儲存空間

| `AUTOSTOP_PROVIDER` | 另外需要 | 網址格式 | 狀態 |
|---|---|---|---|
| `r2`（預設） | `AUTOSTOP_ACCOUNT_ID` | `https://<帳號>.r2.cloudflarestorage.com/<bucket>/<key>` | Colab 實機測過 |
| `s3` | `AUTOSTOP_REGION`（預設 `us-east-1`）；要 path-style 就設 `AUTOSTOP_PATH_STYLE=1` | `https://<bucket>.s3.<region>.amazonaws.com/<key>` | 實驗性 |
| `gcs` | [HMAC 金鑰](https://cloud.google.com/storage/docs/authentication/hmackeys) | `https://storage.googleapis.com/<bucket>/<key>`，用 `GOOG4-HMAC-SHA256` | 實驗性 |
| `custom` | `AUTOSTOP_ENDPOINT`，例如 `https://minio.example.com:9000`，可以帶路徑；結尾如果已經是 `/<bucket>` 會先去掉，因為工具本來就會加上 bucket | path-style，SigV4 | 實驗性 |

「實驗性」的意思是：簽名通過了 AWS 官方的測試範例，網址格式也照各家文件，但還沒有在那種真的 bucket 上傳過。如果你用了，歡迎回報結果。

`colab-autostop presign put|get KEY` 會用同一組設定印出一個預先簽好的網址。

### 常用的啟動選項

| 選項 | 預設 | 意思 |
|---|---|---|
| `--watch PATH` | `/content` | 這裡有檔案被寫入就算有進度（可以給多次）。會取代 `/content`；工作 log、`--done-log` 和 `--results` 的路徑也算，但放在忽略資料夾裡的 `--results` 路徑除外 |
| `--ignore PATH` | 無 | 另外指定寫入不算進度的路徑，底下的東西也都不算；`/content/.config`、`/content/drive`、`/content/sample_data` 一律忽略。放在這些資料夾裡的 `--results` 路徑還是會傳回來，但寫入不算進度，`launch` 和守衛 log 會在一開始就提醒。想讓它算，就把那個路徑也寫進 `--watch` |
| `--gpu-busy-pct N` | 5 | GPU 使用率達到 N % 就算有進度；設 101 等於不看 GPU |
| `--cpu-busy-pct N` | 30 | 工作自己的行程在一次檢查間隔內平均用到一顆核心的 N % 就算有進度；設 `off` 等於不看 CPU |
| `--done-file PATH` | 無 | VM 上額外的完成標記檔 |
| `--done-regex RE` | 無 | `--done-log`（預設是工作 log）有一行符合 RE 就算 DONE |
| `--no-exit-done` | 關 | 給那種啟動背景服務後馬上返回的工作用 |
| `--poll-sec N` | 30 | 守衛多久檢查一次；最後一次會縮短，剛好停在時間上限 |
| `--fallback-wait-min N` | 45 | 上傳失敗或結果不完整時，VM 多留多久 |
| `--skip-storage-check` | 關 | 開機器前不要先寫入再讀回 `<前綴>/storage-check.txt` |
| `--new-timeout`、`--upload-timeout`、`--cli-timeout` | 300、600、150 秒 | 每個 CLI 呼叫的時間上限 |
| `--keep-on-error` | 關 | 啟動失敗時不關 VM，方便除錯 |

完整選項請看 `colab-autostop launch -h`。

## 只用守衛

`colab_autostop/box_guard.sh` 是一支獨立的 bash 腳本，不靠 launcher 也能在筆記本裡用。把它放到 VM 上，在自己電腦簽兩個 PUT 網址（`colab-autostop presign put <前綴>/results.tgz --expires 86400`），然後在背景啟動：

```python
import os, subprocess
os.makedirs("/content/autostop", exist_ok=True)
open("/content/autostop/put_results.url", "w").write("<results.tgz 的 PUT 網址>")
open("/content/autostop/put_status.url", "w").write("<status.txt 的 PUT 網址>")
env = dict(os.environ, AUTOSTOP_RESULTS="/content/out", AUTOSTOP_DONE_FILE="/content/out/DONE",
           AUTOSTOP_IDLE_MIN="20", AUTOSTOP_CAP_MIN="360")
subprocess.Popen(["bash", "/content/box_guard.sh"], env=env, start_new_session=True)
```

你的程式跑完時寫一個 `/content/out/DONE` 就好。如果想把 CPU 當成進度訊號，把工作所在 session 的帶頭行程 pid 寫到 `/content/autostop/job.pid`（或用 `AUTOSTOP_JOB_PID_FILE` 指定）；沒有這個檔，就只看寫檔和 GPU。所有設定都列在腳本開頭。時間都要是整數；守衛遇到不能用的設定值就不會就位，並寫在 `/content/autostop/guard.log`，所以啟動後請看一下這個檔裡有沒有 `armed:`。相對路徑、路徑裡有萬用字元、`//`、`/./` 或 `/../`，或結果路徑放在守衛資料夾裡，也一樣不會就位。

## 安全設計

- **長期有效的金鑰從來不會出現在 VM 上。** VM 只拿到兩個預先簽好的 PUT 網址，每個只能寫一個固定的物件、只能用 PUT，而且只在時間上限再加 24 小時內有效（最多 7 天，這是 SigV4 的上限）。就算網址外流，最糟的情況是有人在過期前覆寫這兩個物件，bucket 裡其他東西都讀不到、列不出來，也刪不掉。
- 下載用的 GET 網址在你自己的電腦上簽，15 分鐘後失效。
- 金鑰從環境變數或檔案讀取，工具不會把它寫到任何地方。本機的啟動紀錄（`~/.colab-autostop/runs/<session>.json`）存的是 session 名稱、開始時間、GPU、時間上限、物件前綴，以及不含金鑰的儲存空間設定：服務商、bucket、帳號 id、region、端點和 path style。
- 建議用專用的 bucket，配一把只能存取這個 bucket 的金鑰。
- 網址放在 VM 的 `/content/autostop`，VM 釋放時就跟著消失。

## 限制

- **長時間的工作還沒有實機測過。** 目前最長的一次實機測試大約 8 分鐘，但預設上限是 12 小時。工作是在背景跑的，沒有任何筆記本儲存格在執行，而 Colab CLI 的文件說 session 會維持到被關掉，或因為閒置被 Colab 收回為止。如果 Colab 在工作結束前收回 VM，守衛會跟著消失，什麼都不會上傳。跑長工作時，請讓工作一邊跑一邊把存檔點存到別的地方。
- **守衛是最後才啟動的。** 在 launcher 印出 `AUTOSTOP ARMED` 之前，不能指望 VM 會自己釋放（見「運作方式」）。守衛如果被 SIGKILL 砍掉，例如 VM 記憶體用完時，也不會重新啟動。
- **釋放 VM 用的是沒有公開文件的端點。** 守衛送 POST 到 `http://$TBE_RUNTIME_ADDR/unassign`，和 `google.colab.runtime.unassign()` 送的是同一個請求。這是 Colab 內部介面，沒有公開文件，隨時可能改掉或拿掉。如果它失敗，守衛會記 log、改試一次 `runtime.unassign()`，之後每隔一分鐘重送一次，總共送 30 次，都失敗才結束。上傳結果是在這之前的另一個步驟，不受影響，但 VM 會繼續扣點，直到 Colab 自己收回或你手動關掉。跑貴的機器時，請自己再準備一道保險，例如排程在上限加緩衝時間後執行 `colab stop`。
- **安靜太久會被當成卡住。** 「有進度」的定義是監看路徑底下有檔案被寫入，或 GPU、CPU 在忙。如果工作只是在等（等遠端 API、慢慢下載到沒被監看的路徑），又超過 `--idle-min` 都沒寫檔，就會被判成 `STUCK`。可以調高 `--idle-min`、多監看幾個路徑，或讓工作定期更新一個心跳檔。只寫到 Google Drive 的工作也一樣，因為 `/content/drive` 預設會忽略，除非 `--watch` 指定了裡面的路徑（還沒在掛載的 Drive 上實機試過）。符號連結只有在連結本身就是 `--watch` 或 `--results` 的路徑時才會跟進去，藏在監看資料夾更深處的不會。
- **CPU 只算工作自己的行程**，也就是 launcher 啟動工作時開的那個 session 裡的所有行程。第一版看的是整台 VM 的 CPU，結果死掉的工作永遠不會被判成 `STUCK`：一台閒著的 Colab CPU 機器，光 Colab 自己的服務就用掉一顆核心的 17% 到 29%，每兩三分鐘還會衝過 30%。工作自己另開新 session 的背景程式（`setsid`、`start_new_session=True`）不會算進去。
- **在忙不代表正常。** 死結但 GPU 或 CPU 一直在轉的程式，或不斷印同一個錯誤的程式，都不會被判成 `STUCK`，只有 `CAP` 能結束它。所以一定要設一個你付得起的上限。
- 全部結果打包成一個檔案、用一個 PUT 請求上傳，而 S3 和 R2 單次 PUT 最多 5 GiB；很大的存檔點請讓工作另外存到別的地方。
- `--upload` 只適合小檔案。CLI 0.8.1 傳一個檔案超過 30 秒就會放棄，在 10 Mbit/s 的網路上大約是 28 MB，調 `--upload-timeout` 也沒有用。大的輸入檔請經過 bucket：先跑 `curl -T data.tgz "$(colab-autostop presign put inputs/data.tgz)"`，再讓工作跑 `curl -fo data.tgz "<colab-autostop presign get inputs/data.tgz 印出的網址>"`。
- 清單類設定用空白分隔，所以不支援含空白的路徑。萬用字元（`*`、`?`、`[`）會被拒絕，請直接給資料夾。含有 `//`、`/./` 或 `/../` 的路徑也會被拒絕，請寫最單純的路徑。
- 簽名帶有時間戳記，負責簽名的那台電腦時間要大致正確。
- `tar` 會把壓縮檔寫在 VM 的磁碟上，所以需要大約等於壓縮後結果大小的空間。
- 自訂端點如果寫明預設連接埠（`https://host:443`），簽進去的 host 可能和 curl 實際送出的不同；請不要寫預設連接埠。
- 守衛需要 bash、`find`、`tar`、`curl`，Colab 的映像檔都有。

## 和其他做法比較

| | colab-autostop | 筆記本最後一格呼叫 `runtime.unassign()`，結果存 Drive | SkyPilot autostop | `colab run` |
|---|---|---|---|---|
| 工作結束後關機 | 會 | 會，前提是最後一格有跑到 | 會 | 會 |
| 工作卡住時關機 | 會，看進度判斷（`STUCK`）加硬上限 | 不會：最後一格永遠跑不到 | 只有硬上限（`wait_for: none`）；卡住但還在跑的工作算忙碌 | 30 秒沒有輸出就會（`--timeout`），總時間沒有上限 |
| 你的電腦關機也有效 | 是 | 是 | 是 | 否：靠本機的 CLI 行程推動 |
| 把結果送出 VM | 物件儲存空間，預先簽好的網址，VM 上沒有金鑰 | 掛載 Drive，需要在 session 裡互動式登入 Google | 它自己的儲存掛載 | 要自己複製 |
| 能用在 Colab | 能 | 能 | 不能，Colab 不在它支援的雲端裡 | 能 |

在 SkyPilot 支援的雲端上，用 SkyPilot 就對了；這個專案存在，是因為 Colab 不在其中，而 Colab 的機器本身也沒有自動停機功能。

## 測試

```bash
python -m unittest -v
```

全部都不需要 Colab，也不需要連上網際網路：

- `tests/test_sign.py`：簽名，包括 AWS SigV4 查詢字串文件裡的範例，以及 R2、S3、GCS、自訂端點的網址格式。
- `tests/test_guard.py`：用假的 `curl`、假的 `nvidia-smi` 和假的 `/proc/stat` 測守衛的狀態機（用結束碼或 regex 判斷 DONE、STUCK、CAP、守衛自己的寫入和忽略路徑不算進度、GPU 忙碌、工作 session 的 CPU 每次檢查分開算而且不算其他 session（另外也用真的 `/proc` 測一個吃滿 CPU 和一個在睡的程式）、`nvidia-smi` 卡住、上傳失敗、釋放失敗、上傳網址不會被打包、不在 Colab 上、結果缺少或是符號連結、`tar` 失敗、打包時檔案還在變動、永遠沒有回應的路徑（和有回應的放在一起）、磁碟滿了、舊的檔案日期、訊號、不能用的設定值），另外把整個 VM 端的啟動流程放在暫存資料夾裡跑一遍。這部分需要 Linux 的 bash 和 GNU 工具，所以只在 Linux 或 WSL 上跑，原生 Windows 和 macOS 會略過。
- `tests/test_launch.py`：用一個假的 `colab` CLI 測 launcher，而且像 shell 包裝腳本那樣多包一層：卡住的 `exec` 和 `new` 會連同整個子行程樹被砍掉；`exec` 卡住、上傳失敗、守衛沒就位、按 Ctrl-C、輸出管線被關掉，都不會留下 VM；不能確定是自己開的 VM 只會回報、不會關掉；session 名稱被另一次啟動搶走時，守衛不會跑到那台 VM 上；同名 session 已存在、CLI 太舊或 session 清單讀不出來，都會拒絕啟動；確認金鑰本身從來沒有被上傳。儲存空間檢查和 `fetch` 則是對 localhost 上的一個小型 HTTP 伺服器測試。

## 授權

MIT。本專案和 Google、Colab 沒有任何關係。
