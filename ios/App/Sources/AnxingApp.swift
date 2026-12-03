import FirebaseCore
import FirebaseMessaging
import GoogleSignIn
import ShelterPresence
import SwiftUI
import UserNotifications

@main
struct AnxingApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    var body: some Scene {
        WindowGroup {
            NavigationStack { AccountView(account: delegate.account) }
                .onOpenURL { _ = GIDSignIn.sharedInstance.handle($0) }
        }
    }
}

@MainActor
final class AppDelegate: NSObject, UIApplicationDelegate, MessagingDelegate, UNUserNotificationCenterDelegate {
    let account = Account()
    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        guard Bundle.main.url(forResource: "GoogleService-Info", withExtension: "plist") != nil else {
            account.error = "此版本缺少 Firebase 用戶端設定檔。"
            return true
        }
        FirebaseApp.configure()
        guard let clientID = FirebaseApp.app()?.options.clientID, !clientID.isEmpty else {
            account.error = "Firebase 用戶端設定缺少 Google 登入 Client ID。"
            return true
        }
        GIDSignIn.sharedInstance.configuration = GIDConfiguration(clientID: clientID)
        UNUserNotificationCenter.current().delegate = self
        Messaging.messaging().delegate = self
        account.configured = true
        return true
    }

    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken token: Data) {
        Messaging.messaging().apnsToken = token
        Messaging.messaging().token { token, _ in
            Task { @MainActor in if let token { await self.account.register(token) } }
        }
    }

    func messaging(_ messaging: Messaging, didReceiveRegistrationToken token: String?) {
        Task { if let token { await account.register(token) } }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completion: @escaping (UNNotificationPresentationOptions) -> Void) {
        account.notify(notification.request.content.userInfo)
        completion([.banner, .sound])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completion: @escaping () -> Void) {
        account.notify(response.notification.request.content.userInfo)
        completion()
    }
}

struct AccountView: View {
    @ObservedObject var account: Account
    @Environment(\.scenePhase) private var phase
    var body: some View {
        Group {
            if let session = account.session {
                ShelterPresenceView(session: session)
            } else {
                VStack(spacing: 18) {
                    Button("使用 Google 登入安行") { Task { await account.login() } }
                        .disabled(!account.configured || account.signingIn)
                    if !account.error.isEmpty { Text(account.error) }
                }
            }
        }
        .safeAreaInset(edge: .bottom) {
            if account.session != nil && !account.error.isEmpty { Text(account.error).font(.footnote) }
        }
        .task(id: account.configured) {
            if account.configured && account.session == nil { await account.login(restore: true) }
        }
        .task(id: phase) {
            if phase == .active { await account.syncNotificationPermission() }
        }
    }
}
