import FirebaseMessaging
import GoogleSignIn
import ShelterPresence
import SwiftUI
import UserNotifications

private struct Credentials: Decodable {
    struct Member: Decodable { let user_id: String }
    let access_token, refresh_token, access_expires_at: String
    let user: Member
}
private struct ServiceFailure: Decodable, LocalizedError {
    var code: String? = nil
    let message: String
    var errorDescription: String? { message }
}

@MainActor
final class Account: ObservableObject {
    @Published var session: ShelterSession?
    @Published var configured = false
    @Published var signingIn = false
    @Published var error = ""
    private var credentials: Credentials?
    private var renewal: Task<Credentials, Error>?
    private var pendingNotifications: [[AnyHashable: Any]] = []
    private var pushToken: String?
    private let deviceID: String
    private let baseURL: URL?

    init() {
        let defaults = UserDefaults.standard
        deviceID = defaults.string(forKey: "installationID") ?? UUID().uuidString
        defaults.set(deviceID, forKey: "installationID")
        baseURL = (Bundle.main.object(forInfoDictionaryKey: "ANXINGBaseURL") as? String).flatMap { URL(string: $0) }
    }

    private func request(_ path: String, _ body: [String: Any], bearer: String? = nil,
                         method: String? = nil) async throws -> Data {
        guard let baseURL, baseURL.scheme == "https", baseURL.host != nil else {
            throw ServiceFailure(message: "請在 Xcode 設定 HTTPS API 網址。")
        }
        var req = URLRequest(url: baseURL.appendingPathComponent(path))
        req.httpMethod = method ?? (bearer == nil ? "POST" : "PUT")
        if let bearer { req.setValue("Bearer " + bearer, forHTTPHeaderField: "Authorization") }
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if req.httpMethod != "DELETE" { req.httpBody = try JSONSerialization.data(withJSONObject: body) }
        let (data,response) = try await URLSession.shared.data(for: req)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            throw (try? JSONDecoder().decode(ServiceFailure.self, from: data))
                ?? ServiceFailure(message: "登入或裝置註冊失敗。")
        }
        return data
    }

    func login(restore: Bool = false) async {
        if restore && !GIDSignIn.sharedInstance.hasPreviousSignIn() { return }
        guard !signingIn else { return }
        signingIn = true
        defer { signingIn = false }
        do {
            guard let controller = UIApplication.shared.connectedScenes
                .compactMap({ $0 as? UIWindowScene }).flatMap(\.windows)
                .first(where: \.isKeyWindow)?.rootViewController else { return }
            let user: GIDGoogleUser
            if restore {
                user = try await GIDSignIn.sharedInstance.restorePreviousSignIn()
            } else {
                let result = try await GIDSignIn.sharedInstance.signIn(withPresenting: controller)
                user = result.user
            }
            guard let idToken = user.idToken?.tokenString else {
                throw ServiceFailure(message: "Google 尚未提供登入憑證。")
            }
            let data = try await request("auth/google",["device_id":deviceID,"id_token":idToken])
            let auth = try JSONDecoder().decode(Credentials.self, from:data)
            credentials = auth
            guard let baseURL else { throw URLError(.badURL) }
            session = ShelterSession(baseURL:baseURL,accountID:auth.user.user_id,
                refreshAfterUnauthorized: { [weak self] rejected in
                    guard let self else { throw URLError(.userAuthenticationRequired) }
                    return try await self.accessToken(rejected: rejected)
                }) { [weak self] in
                guard let self else { throw URLError(.userAuthenticationRequired) }
                return try await self.accessToken()
            }
            for info in pendingNotifications { session?.handleNotification(info) }
            pendingNotifications.removeAll()
            error = ""
            _ = try await UNUserNotificationCenter.current().requestAuthorization(options:[.alert,.sound])
            await syncNotificationPermission()
        } catch { self.error = error.localizedDescription }
    }

    private func accessToken(rejected: String? = nil) async throws -> String {
        guard let auth = credentials else { throw URLError(.userAuthenticationRequired) }
        if let renewal { return try await renewal.value.access_token }
        if rejected != auth.access_token, let expiry = ISO8601DateFormatter().date(from: auth.access_expires_at),
           expiry.timeIntervalSinceNow > 30 { return auth.access_token }
        let task = Task {
            let data = try await request("auth/refresh",["refresh_token":auth.refresh_token])
            return try JSONDecoder().decode(Credentials.self, from:data)
        }
        renewal = task
        defer { renewal = nil }
        let updated: Credentials
        do {
            updated = try await task.value
        } catch let failure as ServiceFailure where failure.code == "REFRESH_INVALID" {
            credentials = nil
            session = nil
            error = failure.localizedDescription
            throw failure
        }
        credentials = updated
        return updated.access_token
    }

    func register(_ token: String) async {
        pushToken = token
        guard credentials != nil else { return }
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        guard [.authorized,.provisional,.ephemeral].contains(settings.authorizationStatus) else { return }
        do {
            try await updateDevice(["platform":"ios","push_token":token,"earthquake_notifications":false],
                                   method: "PUT")
            error = ""
        } catch { self.error = error.localizedDescription }
    }

    private func updateDevice(_ body: [String: Any], method: String) async throws {
        let path = "devices/" + deviceID
        let bearer = try await accessToken()
        do {
            _ = try await request(path, body, bearer: bearer, method: method)
        } catch let failure as ServiceFailure where failure.code == "SESSION_EXPIRED" {
            let refreshed = try await accessToken(rejected: bearer)
            _ = try await request(path, body, bearer: refreshed, method: method)
        }
    }

    func syncNotificationPermission() async {
        guard credentials != nil else { return }
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        if settings.authorizationStatus == .denied {
            do {
                try await updateDevice([:], method: "DELETE")
                error = ""
            } catch { self.error = error.localizedDescription }
        } else if [.authorized, .provisional, .ephemeral].contains(settings.authorizationStatus) {
            UIApplication.shared.registerForRemoteNotifications()
            if let pushToken { await register(pushToken) }
        }
    }

    func notify(_ info: [AnyHashable: Any]) {
        if let session { session.handleNotification(info) } else { pendingNotifications.append(info) }
    }
}
