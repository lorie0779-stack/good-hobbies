# good-hobbies 部署指南：Fly.io（後端）+ GitHub Pages（前端）

後端 FastAPI → Fly.io（持久 volume）。前端靜態 → GitHub Pages。
金幣與任務資料只在登入後的 session 才能讀寫。密碼與簽章金鑰只放在 Fly secrets，不進 git、不進 HTML。

---

## 架構重點

| 端點 | 誰可以叫 |
|---|---|
| `GET /api/health` | 公開（Fly health check） |
| `POST /api/auth/login` | 公開。對 `ADMIN_PASSWORD` / `ADMIN_PASSWORD_HASH` 或選用的 `PLAYER_PASSWORD` |
| `GET /api/auth/me`、`POST /api/auth/logout` | 已登入（player 或 admin） |
| `GET /api/status`、`GET /api/tasks`、`GET/POST /api/transactions` | 已登入（player 或 admin） |
| `PUT /api/admin/tasks`、`POST /api/admin/tasks/restore-defaults` | 只有 admin |

- 登入成功回傳短期 HMAC token（預設 12 小時）。瀏覽器放在 `sessionStorage`，用 `Authorization: Bearer` 送出。
- **不用 cookie**。Pages（`https://lorie0779-stack.github.io`）和 API（`https://good-hobbies-api.fly.dev`）不同網站，第三方 cookie 不可靠。CORS 只放行這個 Pages origin、本機 `localhost` / `127.0.0.1` 任意 port，以及 `file://` 的 `Origin: null`。`allow_credentials` 是關閉的。
- 管理員密碼至少 8 字元；玩家密碼至少 4 字元。設了 `*_PASSWORD_HASH` 就忽略對應的明碼。
- 雜湊格式是 `pbkdf2_sha256$<iterations>$<salt>$<hash>`（至少 100,000 次）。產生方式見下方，密碼從終端機讀，不要寫在指令參數裡。
- 同一 IP 連續登入失敗會鎖定（預設 8 次 / 10 分鐘，記在單一 uvicorn process 的記憶體；機器重開會歸零）。
- DB：raw sqlite3，`DATABASE_PATH`（Fly 上是 `/data/database.db`）。
- **build context = repo root**。`restore-defaults` 會讀 `frontend/tasks.json`。

玩家密碼只開金幣頁。管理後台與行為洞察只接受 admin。兩個都沒設時，金幣頁用管理員密碼登入。

---

## A. 後端 → Fly.io（在 repo root 執行）

第一次建立 app / volume 的指令維持不變：

```bash
cd ~/Desktop/good-hobbies
fly apps create good-hobbies-api
fly volumes create good_hobbies_data --region nrt --size 1
```

### 必做：輪替密鑰（舊的靜態 token 與前端密碼已公開，不能再用）

先前寫在前端 HTML 裡的 API token 與管理員 PIN 已在 git 歷史裡，視為外洩。
**不要沿用舊值。** 部署這版之後，舊的 `Authorization: Bearer <舊 token>` 會一律 401。

在自己的機器上產生新值（輸出只貼進 `fly secrets set`，不要提交）：

```bash
cd ~/Desktop/good-hobbies
python -m backend.auth secret
# 上面印出的字串就是 AUTH_SECRET

python -m backend.auth hash
# 會問兩次密碼（至少 8 字元）。印出的字串就是 ADMIN_PASSWORD_HASH
```

寫入 Fly，並拿掉已經沒有用、而且外洩過的 `API_TOKEN`：

```bash
fly secrets set \
  AUTH_SECRET='<python -m backend.auth secret 的輸出>' \
  ADMIN_PASSWORD_HASH='<python -m backend.auth hash 的輸出>' \
  AUTH_TOKEN_TTL_SECONDS=43200 \
  AUTH_TOKEN_VERSION=1 \
  --app good-hobbies-api

fly secrets unset API_TOKEN --app good-hobbies-api
```

想讓孩子不用管理員密碼就能記金幣時，再加一個不同的玩家密碼（至少 4 字元）：

```bash
fly secrets set PLAYER_PASSWORD='<與管理員不同的家庭密碼>' --app good-hobbies-api
```

也可以改放 `PLAYER_PASSWORD_HASH`。`python -m backend.auth hash` 要求至少 8 字元；更短的玩家 PIN 請用 `PLAYER_PASSWORD` 明碼。明碼與雜湊同時存在時，只用雜湊。

然後部署後端（**不要**順便打 restore-defaults，那會蓋掉線上任務）：

```bash
fly deploy
```

`fly secrets set` 會重啟機器。secret 不會進映像檔，也不要寫進 `fly.toml` 的 `[env]`。

### 以後要換密碼或踢掉所有登入

換管理員密碼：再跑一次 `python -m backend.auth hash`，然後

```bash
fly secrets set ADMIN_PASSWORD_HASH='<新雜湊>' --app good-hobbies-api
```

若之前用的是明碼 `ADMIN_PASSWORD`，換成雜湊後把明碼刪掉，避免兩套並存讓人搞混：

```bash
fly secrets unset ADMIN_PASSWORD --app good-hobbies-api
```

要立刻讓所有手機／平板的登入失效（不必等 token 過期）：

```bash
# 二選一
fly secrets set AUTH_SECRET='<新的 python -m backend.auth secret>' --app good-hobbies-api
fly secrets set AUTH_TOKEN_VERSION=2 --app good-hobbies-api
```

### 驗證

```bash
curl https://good-hobbies-api.fly.dev/api/health
# {"status":"ok"}

curl -i https://good-hobbies-api.fly.dev/api/status
# 401

curl -i -X POST https://good-hobbies-api.fly.dev/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"password":"<新的管理員密碼>"}'
# 200，body 有 token / role=admin。不要把這次回應存進 repo。

# 舊的靜態 Bearer（git 歷史裡那個）必須是 401
curl -i -H 'Authorization: Bearer <舊token>' https://good-hobbies-api.fly.dev/api/status
```

### 灌入既有 DB（保留金幣／帳本）

volume 啟動時會自建空 DB。要保留帳本時先刪再上傳：

```bash
fly ssh console --app good-hobbies-api -C "sh -c 'rm -f /data/database.db /data/database.db-wal /data/database.db-shm'"
fly ssh sftp put <你的 database.db 路徑> /data/database.db --app good-hobbies-api
fly apps restart good-hobbies-api
```

這會動到線上金幣帳本，做之前先確認。

---

## B. 前端 → GitHub Pages

- **正式網址：`https://lorie0779-stack.github.io/good-hobbies/`**
- `frontend/auth.js` 的 `resolveApiBase()`：localhost → `127.0.0.1:8001`；`github.io` → Fly；其餘走同源 `/api`。
- 可用 localStorage `api_base_override` 手動覆寫 API 位址。
- repo 必須維持 **public**（免費 Pages 限公開 repo）。頁面上不放任何密鑰。

後端 secrets 與 `fly deploy` 完成後再更新頁面，否則登入會先失敗：

```bash
~/Desktop/good-hobbies/deploy-frontend.sh
```

腳本會拒絕部署仍寫死 `API_TOKEN` 或 `ADMIN_PWD` 的 HTML。
首次需到 GitHub repo → Settings → Pages → Source 設 `gh-pages` / `root`。

上線後用瀏覽器走一次：金幣頁登入 → 記一筆 → 登出；管理後台用管理員密碼才能進，玩家密碼要被拒絕。

---

## C. 本機

```bash
pip install -r backend/requirements-dev.txt
export AUTH_SECRET="$(python -m backend.auth secret)"
export ADMIN_PASSWORD='local-dev-password'
uvicorn backend.main:app --port 8001
pytest
```

沒有 `AUTH_SECRET`（至少 32 字元）或可用的管理員／玩家密碼時，除了 `/api/health` 以外會回 503，不會退回任何預設密碼。

---

## D. 注意事項

- **冷啟動**：Fly scale-to-zero，閒置後首次請求約慢數秒。
- **金幣↔星星**：前端 10 金幣 = 1 星（`COINS_PER_STAR=10`）。
- 登出只清掉這個分頁的 token。token 在過期前仍然有效；要作廢請換 `AUTH_SECRET` 或增加 `AUTH_TOKEN_VERSION`。
- 單 worker（Dockerfile `--workers 1`）才讓登入失敗次數的記憶體鎖定有效。不要把 workers 調大，除非鎖定改到共用儲存。
