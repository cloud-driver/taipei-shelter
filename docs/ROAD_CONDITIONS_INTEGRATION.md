# 第四人道路災情與即時改道

本模組依 ANXING API v0.2 開發，使用現有 OSM 步行圖與 SQLite。演練事件固定路網版本，路況以事件、路網版本和 OSM 路段 ID 區分。道路封閉生效時，安行的步行算路會排除該路段。

## API

| 方法與路徑 | 整合行為 |
| --- | --- |
| GET `/api/v1/road-segments/nearby` | 依指定版本搜尋 60 公尺內的 OSM 折線，回傳距離、投影點與 GeoJSON。 |
| POST `/api/v1/road-reports` | 驗證路段與選填的 GPS 樣本，接受封閉或 1–5 級擁擠回報。使用 UUID 型別的 `Idempotency-Key`。 |
| GET `/api/v1/road-reports/{report_id}` | 讀取本人回報的最新審核狀態。 |
| GET `/api/v1/road-segments/{edge_id}/traffic` | 讀取有效確認封閉數、各級擁擠人數、生效權重和路況版本。 |
| GET `/api/v1/admin/road-reports` | 管理員依事件及狀態分頁。 |
| PATCH `/api/v1/admin/road-reports/{report_id}` | 確認、駁回或解除。以 `expected_version` 保護併發審核並保存理由。 |

同一帳號、同一事件、路段與類型在五分鐘內的有效重複回報回傳既有紀錄。成功結果以帳號與 key 保存 24 小時，之後提交的新回報可重新使用該 key。相同 key、相同請求回傳原始成功回應。換內容則回 `IDEMPOTENCY_KEY_REUSED`。單一程序中相同 key 的處理中重送回 `REQUEST_IN_PROGRESS`。SQLite 交易在不同程序間序列化寫入，後到者讀取已完成的回應。

GPS 樣本使用事件的精度與時效設定，容許樣本時間較伺服器快 10 秒。原始經緯度只用於本次核對，資料庫保存選定路段和觀測時間。

## 與 Sakana 共用的服務

一般啟動的 FastAPI 應用程式已掛載全部道路 API。道路模組使用同一份 SQLite、登入權限、臺北市界和演練事件。Sakana 的在途導航與避難所擁擠仍共用同一個 `routing_revision`。

| 接口 | 接入時需要的資料與操作 |
| --- | --- |
| `road_actor` | 將第一人的 App session 映射為 `Actor(user_id, is_admin)`。未登入或停用沿用共用的 v0.2 錯誤。 |
| `NavigationPort.event`、`inside_taipei` | 第二人的事件、固定路網及臺北市界服務。每個路網版本重用同一個唯讀 `SegmentIndex`。事件若已結束，歷史查詢及到期工作仍可取得其事件資料。 |
| `NavigationPort.revision`、`set_traffic` | 寫入導航現有的 `v1_road_status`，並遞增道路與避難所共用的 `routing_revision`。 |
| `NavigationPort.active_routes`、`mark_reroute` | 用事件和路段 ID 查詢仍在途的路線。以條件更新標記 `reroute_required`，真正改變狀態或理由時回 `True`。已完成、被取代和到期的路線不應更新。保留已改道的狀態，並可將先前的擁擠理由升級為道路封閉。 |
| `NotificationPort.enqueue` | 在同一 SQLite 交易排入 `route_changed`，理由為 `road_closed` 或 `road_congested`。由第一人的背景工作在提交後發送，同一 `notification_id` 用於重試。通知依事件結束時間截止。 |
| `RoadService.maintain` | 既有背景工作定期更新到期的道路擁擠。道路查詢和導航 API 也會在使用路況前處理到期。 |

審核、路線狀態、版本和通知排程使用同一個連線與交易。各 adapter 的寫入方法要使用傳入的 `conn`，提交和回滾由呼叫端管理。算路期間可使用已讀取的快照；寫入新路線前要再比對共用版本，變動時依 v0.2 重新計算或回 `ROUTING_STATE_CHANGED`。

## 算路與無替代路線

1. 既有導航從 `v1_road_status` 讀取封閉路段及擁擠權重，使用 Sakana 的 `WalkingGraph.weighted_dijkstra` 算路。
2. 實際里程使用路段長度和既有的起訖接駁距離。估計通行時間使用加權成本。
3. 若最近路網節點之間無路，且事件已有確認封閉，導航不改吸附到更遠節點，避免用未查核接駁線跳過封閉。導航 API 回 `409 NO_ROUTE`，既有失效路線保留 `reroute_required`。只有成功建立替代路線後，舊線才轉為 `superseded`。

## 檔案與驗證

- 新增 `app/road_conditions/` 與 `app/v1/road_adapter.py`。
- 新增 `tests/test_road_conditions.py`、`tests/test_v1_road_integration.py` 及本對接說明。
- 修改 `app/main.py`、`app/v1/{db,router,routing_service,crowd,crowd_worker}.py` 和 `.github/workflows/ci.yml`。Python CI 測試在 Windows 與 Ubuntu 各使用 Python 3.11 和 3.12。
- 道路資料表為 `road_reports`、`road_report_audit`、`road_report_replays`。初始化可重跑，資料庫檔取用既有 SQLite。
- 執行環境沿用現有 FastAPI、Pydantic 和 Python 標準函式庫。測試沿用 pytest、httpx 和 Ruff。

Windows PowerShell 先設 `$env:PYTHONUTF8 = '1'`，Linux shell 先設 `export PYTHONUTF8=1`。以下以虛擬環境裡的 Python 執行，兩個平台使用相同測試指令。

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -v tests/test_road_conditions.py tests/test_v1_road_integration.py
python -m pytest -ra
python -m ruff check .
python -m ruff format --check .
```

真實 OSM 快照測試會用固定座標選取並封閉一條真實道路，再驗證解除。整合測試透過正常的 FastAPI App 發請求，使用暫存 SQLite、既有登入驗證、實際導航路線和通知佇列。Google token 驗證、FCM 對外傳送使用測試替身，因此可在沒有外部憑證時重跑。

實機驗收時，使用獨立演練資料庫，執行 `python -m app.cli seed-v1-event` 後，以既有 Google 登入及 FCM 設定啟動服務。先用有登記推播的測試裝置建立路線，再由管理員確認封閉該路段。驗證手機收到道路封閉提醒、原路線顯示需改道、替代路線避開封閉路段。最後解除回報，確認新算的路線可以使用已開放的路段。
