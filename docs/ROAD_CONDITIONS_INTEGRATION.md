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

## 接入第三人分支

在應用程式組裝處使用共用 SQLite 與既有登入依賴。現有原型交由測試程式掛載道路 API，正式掛載要等共用事件、身分、導航和通知實作可用。

```python
from app.road_conditions.api import make_road_router
from app.road_conditions.service import RoadService

roads = RoadService(db, navigation_adapter, notification_adapter)
app.include_router(make_road_router(roads, authenticate_app_actor))
```

| 接口 | 接入時需要的資料與操作 |
| --- | --- |
| `authenticate_app_actor` | 將第一人的 App session 映射為 `Actor(user_id, is_admin)`。未登入或停用沿用共用的 v0.2 錯誤。 |
| `NavigationPort.event`、`inside_taipei` | 第二人的事件、固定路網及臺北市界服務。每個路網版本重用同一個唯讀 `SegmentIndex`。事件若已結束，歷史查詢及到期工作仍可取得其事件資料。 |
| `NavigationPort.revision`、`bump_revision` | 接入道路與避難所共用、單調遞增的 `routing_revision`。 |
| `NavigationPort.active_routes`、`mark_reroute` | 用事件和路段 ID 查詢仍在途的路線。以條件更新標記 `reroute_required`，真正改變狀態或理由時回 `True`。已完成、被取代和到期的路線不應更新。保留已改道的狀態，並可將先前的擁擠理由升級為道路封閉。 |
| `NotificationPort.enqueue` | 在同一 SQLite 交易排入 `route_changed`，理由為 `road_closed` 或 `road_congested`。由第一人的背景工作在提交後發送，同一 `notification_id` 用於重試。通知依事件結束時間截止。 |
| `RoadService.expire_due` | 背景工作在共用交易內掃描事件到期的擁擠紀錄。路況讀取和算路快照也會觸發到期處理。 |

審核、路線狀態、版本和通知排程使用同一個連線與交易。各 adapter 的寫入方法要使用傳入的 `conn`，提交和回滾由呼叫端管理。算路期間可使用已讀取的快照；寫入新路線前要再比對共用版本，變動時依 v0.2 重新計算或回 `ROUTING_STATE_CHANGED`。

## 算路與無替代路線

1. 在資料庫交易內呼叫 `roads.routing_snapshot(conn, event_id, graph_version)`。
2. 交給 `route_between(graph, snapshot, origin_node, destination_node, needs)` 算單一目的地，或把快照的 `blocked_edges`、`edge_weights` 傳給 `WalkingGraph.dijkstra` 一次計算多個目的地的最短加權步行時間。
3. 路線里程以實際路段長度加總。估計通行時間使用加權成本，最近合格避難所仍由第二人的導航依契約選擇。
4. 拋出 `RoadError(409, 'NO_ROUTE', ...)` 時由導航 API 回覆 v0.2 錯誤。只有替代路線成功建立後才把舊線改為 `superseded`。若找不到替代路線，舊線仍是 `reroute_required`。

## 檔案與驗證

- 新增 `app/road_conditions/__init__.py`、`api.py`、`integration.py`、`matching.py`、`models.py`、`routing.py`、`service.py`、`store.py`。
- 新增 `tests/test_road_conditions.py` 及本對接說明。
- 修改 `app/osm_graph.py`，讓既有 Dijkstra 選擇性接受權重。修改 `.github/workflows/ci.yml`，在 Windows 與 Ubuntu 測試 Python 3.11 和 3.12。
- 道路資料表為 `road_reports`、`road_report_audit`、`road_report_replays`。初始化可重跑，資料庫檔取用既有 SQLite。
- 執行環境沿用現有 FastAPI、Pydantic 和 Python 標準函式庫。測試沿用 pytest、httpx 和 Ruff。

以下 Python 指令適用於 Windows PowerShell 和 Linux。

```sh
python -m pip install -r requirements-dev.txt
python -m pytest tests/test_road_conditions.py
python -m pytest
python -m ruff check .
python -m ruff format --check .
```
