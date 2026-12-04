# 安行演練 iOS App

此目錄有 iOS 17 以上的 SwiftUI 應用程式，以及可匯入另一個 App 的 ShelterPresence 套件。App 使用 Google 登入，呼叫同一台 Linux 後端的 `/api/v1`，並透過 Firebase Cloud Messaging 接收評分及改道提醒。

## Linux 聯調

1. 依 `docs/DEBIAN.md` 設定 Python、HTTPS、`SHELTER_ALLOWED_HOSTS` 與服務帳號可寫入的 `SHELTER_DATA_DIR`。SQLite 使用 3.35 以上版本。
2. 設定 `ANXING_GOOGLE_CLIENT_IDS` 為此 iOS OAuth Client ID。FCM 使用同一 Firebase 專案的 `ANXING_FCM_PROJECT_ID` 與 `ANXING_FCM_CREDENTIALS_FILE`，服務帳號需有發送訊息權限。
3. 啟動既有 FastAPI 服務。在尚無演練事件的測試資料庫中，以相同資料目錄執行 `python -m app.cli seed-v1-event`。用 `GET /api/v1/health` 確認就緒。
4. 報到、路線狀態與各裝置的待發通知會在同一筆 SQLite 交易提交。服務背景工作每五秒檢查滑動視窗，送出通知，並在傳送失敗時退避重試至有效期限。App 開啟時也會向伺服器查詢狀態。斷線期間畫面僅在後端確認後更新報到或離場。

## iPhone 建置

1. 在 Firebase 註冊自己的 iOS bundle ID，啟用 Google 登入用戶端設定，將該 App 的 `GoogleService-Info.plist` 放進 `App/Sources/`。在 Firebase Cloud Messaging 設定上傳 Apple APNs 金鑰。私密金鑰留在管理環境。
2. 在有 Xcode 與 XcodeGen 的 Mac，從 `ios/App` 執行 `xcodegen generate`，開啟產生的 `Anxing.xcodeproj`。選取 Anxing target，設定簽署團隊及相同的 bundle ID，並確認 Push Notifications capability 與 provisioning profile 相符。
3. 在 target 的 User-Defined Build Settings 設定 `ANXING_API_URL`（完整 HTTPS 網址，結尾為 `/api/v1`）及 `GOOGLE_REVERSED_CLIENT_ID`（plist 中的 `REVERSED_CLIENT_ID`）。選擇實機執行。再次執行 XcodeGen 前，將需要保留的設定寫入本機專案設定檔。
4. Google 登入後允許通知與使用 App 期間的精確定位。從目前位置規劃，或在整合的既有 App 中帶入原路線。前景定位依事件 policy 取得兩筆相隔足夠時間的樣本。GPS 不可用時，有效路線提供「我已抵達」，報到後提供「我已離開」。在場人數統計的是已報到帳號。

Firebase 與 Google 登入設定可參閱 [FCM Apple 用戶端](https://firebase.google.com/docs/cloud-messaging/ios/get-started) 及 [Google 登入](https://developers.google.com/identity/sign-in/ios/sign-in)。

## 匯入既有 App

在 Xcode 加入本機 Swift Package `ios/`。每個登入帳號建立自己的 `ShelterSession(baseURL:accountID:routeID:accessToken:)` 並由宿主保存。傳入既有路線 ID 或省略以直接規劃，accessToken 閉包回傳有效的安行 Bearer token。以 `ShelterPresenceView(session:)` 顯示畫面。FCM token 變更時沿用既有 `PUT /devices/{device_id}`，通知點擊或前景收到通知時將 userInfo 交給 `session.handleNotification(_:)`。宿主的 Info.plist 需有 `NSLocationWhenInUseUsageDescription`。可參考同目錄的 App 原始碼。

## 四帳號驗收

在同一演練中讓四個帳號先規劃至同一場所。前三個帳號報到並各送出一次 5 級評分，確認在場人數為 3。第四個帳號的 App 在前景收到通知或輪詢發現目的地暫停時，以目前有效定位自動改往其他場所。定位不足或重算失敗時，畫面提供手動改道按鈕。前三人離場後人數應下降，近期分數會保留至滑動視窗屆滿。評分過期後重新查場所及導航，仍然開設的場所會恢復推薦。以 `python -m pytest tests/test_v1_presence.py` 執行對應的伺服器整合測試。
