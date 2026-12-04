import CoreLocation
import Foundation
import Combine

/// Create a separate session for each authenticated account.
@MainActor
public final class ShelterSession: NSObject, ObservableObject, CLLocationManagerDelegate {
    @Published var route: WalkingRoute?
    @Published var visit: Visit?
    @Published var occupancy: Occupancy?
    @Published var message = ""
    @Published private(set) var manualRerouteID: String?
    @Published var busy = false
    @Published var latest: CLLocation?

    private let api: PresenceAPI
    private let manager: CLLocationManager
    private let storageKey: String
    private var drill: Drill?
    private var shelters = [String: Shelter]()
    private var previousFix: CLLocation?
    private var autoAttemptedRouteID: String?
    private var visible = false
    private var pendingPushes: [[AnyHashable: Any]] = []
    private var refreshAfterOperation = false
    private var requestedRoute: String?
    private var pendingRoute: (body: [String: Any], key: String)?
    private var pendingArrival: (body: [String: Any], key: String)?
    var pollSeconds: Double { drill?.policy.route_poll_seconds ?? 15 }

    public convenience init(baseURL: URL, accountID: String, routeID: String? = nil,
                refreshAfterUnauthorized: ((String) async throws -> String)? = nil,
                accessToken: @escaping () async throws -> String) {
        self.init(api: PresenceAPI(baseURL: baseURL, token: accessToken, renew: refreshAfterUnauthorized),
                  accountID: accountID, routeID: routeID, manager: CLLocationManager())
    }

    init(api: PresenceAPI, accountID: String, routeID: String?, manager: CLLocationManager) {
        self.api = api
        self.manager = manager
        storageKey = "ShelterPresence.route." + api.baseURL.absoluteString + "." + accountID
        requestedRoute = routeID
        super.init()
        manager.delegate = self
        manager.desiredAccuracy = kCLLocationAccuracyBest
    }

    public func handleNotification(_ info: [AnyHashable: Any]) {
        guard ["route_changed", "crowd_rating_requested"].contains(info["type"] as? String ?? "") else { return }
        guard let id = info["notification_id"] as? String, UUID(uuidString: id) != nil,
              !pendingPushes.contains(where: { $0["notification_id"] as? String == id }),
              !(UserDefaults.standard.stringArray(forKey: storageKey + ".notifications") ?? []).contains(id)
        else { return }
        pendingPushes.append(info)
        if visible {
            if busy { refreshAfterOperation = true }
            else { Task { await refresh() } }
        }
    }

    func setVisible(_ value: Bool) {
        visible = value
        if !value {
            manager.stopUpdatingLocation()
            previousFix = nil
            latest = nil
        } else {
            if manager.authorizationStatus == .notDetermined { manager.requestWhenInUseAuthorization() }
            updateLocationAccess()
        }
    }

    private func updateLocationAccess() {
        if visible && [.authorizedAlways, .authorizedWhenInUse].contains(manager.authorizationStatus) {
            manager.startUpdatingLocation()
        }
    }

    public func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        updateLocationAccess()
    }

    public func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {
        previousFix = nil
        latest = nil
    }

    private func guarded(_ operation: () async throws -> Void) async {
        guard !busy else { return }
        busy = true
        defer {
            busy = false
            if refreshAfterOperation {
                refreshAfterOperation = false
                if visible { Task { await refresh() } }
            }
        }
        do {
            try await operation()
            message = ""
        } catch {
            message = error.localizedDescription
        }
    }

    private func saveRoute(_ value: WalkingRoute?) {
        if route?.route_id != value?.route_id {
            previousFix = nil
            manualRerouteID = nil
            autoAttemptedRouteID = nil
            pendingRoute = nil
        }
        route = value
        if let value, value.status == "active" || value.status == "reroute_required" {
            UserDefaults.standard.set(value.route_id, forKey: storageKey)
        } else {
            UserDefaults.standard.removeObject(forKey: storageKey)
        }
    }

    func refresh() async {
        await guarded {
            let active: Drill
            do {
                active = try await api.call("events/active")
            } catch let error as APIError where error.code == "NO_ACTIVE_EVENT" {
                drill = nil
                visit = nil
                occupancy = nil
                previousFix = nil
                saveRoute(nil)
                throw error
            }
            if active.event_id != drill?.event_id {
                previousFix = nil
                shelters.removeAll()
                visit = nil
                route = nil
                occupancy = nil
                pendingArrival = nil
                pendingRoute = nil
            }
            drill = active
            let query = [URLQueryItem(name: "event_id", value: active.event_id)]
            let current: Presence = try await api.call("me/presence", query: query)
            if let current = current.check_in { visit = current }
            else if visit?.status == "present" { visit = nil }
            let push = pendingPushes.first
            let relevant = push?["event_id"] as? String == active.event_id
            if relevant, let cid = push?["check_in_id"] as? String {
                do {
                    let requested: Visit = try await api.call("check-ins/" + cid)
                    if visit == nil || visit?.check_in_id == cid { visit = requested }
                } catch let error as APIError where error.code == "NOT_FOUND" {
                    // A stale notification can outlive the resource or its account session.
                }
            }
            let rid = requestedRoute ?? UserDefaults.standard.string(forKey: storageKey)
                ?? (relevant ? push?["route_id"] as? String : nil)
            if let rid {
                do {
                    let current: WalkingRoute = try await api.call("routes/" + rid)
                    saveRoute(current.event_id == active.event_id ? current : nil)
                } catch let error as APIError where error.code == "NOT_FOUND" {
                    saveRoute(nil)
                }
                requestedRoute = nil
            }
            if visible, visit?.status != "present", let current = route,
               current.needsShelterReroute, autoAttemptedRouteID != current.route_id {
                if planningLocation == nil {
                    manualRerouteID = current.route_id
                } else {
                    autoAttemptedRouteID = current.route_id
                    do {
                        try await requestPlan()
                    } catch {
                        manualRerouteID = current.route_id
                        throw error
                    }
                }
            }
            try await loadShelter()
            if let id = push?["notification_id"] as? String {
                pendingPushes.removeFirst()
                let key = storageKey + ".notifications"
                let recent = UserDefaults.standard.stringArray(forKey: key) ?? []
                UserDefaults.standard.set(Array((recent + [id]).suffix(256)), forKey: key)
            }
        }
    }

    private var shelterID: String? { visit?.shelter_id ?? route?.shelter_id }

    private func loadShelter() async throws {
        guard let drill, let sid = shelterID else { occupancy = nil; return }
        let query = [URLQueryItem(name: "event_id", value: drill.event_id)]
        occupancy = try await api.call("shelters/" + sid + "/occupancy", query: query)
        guard shelters[sid] == nil else { return }
        var cursor: String?
        repeat {
            var pageQuery = query + [URLQueryItem(name: "limit", value: "100")]
            if let cursor { pageQuery.append(URLQueryItem(name: "cursor", value: cursor)) }
            let page: ShelterPage = try await api.call("shelters", query: pageQuery)
            for item in page.items { shelters[item.shelter_id] = item }
            cursor = page.next_cursor
        } while shelters[sid] == nil && cursor != nil
    }

    func plan() async {
        await guarded {
            try await requestPlan()
            try await loadShelter()
        }
    }

    private var planningLocation: CLLocation? {
        guard let fix = latest, let policy = drill?.policy,
              CLLocationCoordinate2DIsValid(fix.coordinate),
              (-policy.gps_max_age_seconds...10).contains(fix.timestamp.timeIntervalSinceNow),
              fix.horizontalAccuracy > 0, fix.horizontalAccuracy <= policy.gps_max_accuracy_m else { return nil }
        return fix
    }

    private func requestPlan() async throws {
        guard let active = drill else { throw APIError(message: "請先取得演練事件。") }
        if pendingRoute == nil {
            guard let fix = planningLocation else {
                throw APIError(message: "請開啟定位並等候準確的目前位置。")
            }
            var body: [String: Any] = ["event_id":active.event_id,
                "origin":["lat":fix.coordinate.latitude,"lon":fix.coordinate.longitude]]
            if let route, ["active","reroute_required"].contains(route.status) {
                body["previous_route_id"] = route.route_id
            }
            pendingRoute = (body,UUID().uuidString)
        }
        guard let pendingRoute else { return }
        do {
            let new: WalkingRoute = try await api.call("routes","POST",body:pendingRoute.body,key:pendingRoute.key)
            self.pendingRoute = nil
            self.pendingArrival = nil
            visit = nil
            previousFix = nil
            saveRoute(new)
        } catch let error as APIError {
            if !error.retryable { self.pendingRoute = nil }
            throw error
        }
    }

    private func movement(_ samples: [CLLocation]?) -> [String: Any] {
        guard let samples else { return ["method":"manual"] }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime,.withFractionalSeconds]
        return ["method":"gps","fixes":samples.map { fix -> [String:Any] in
            ["location":["lat":fix.coordinate.latitude,"lon":fix.coordinate.longitude],
             "accuracy_m":fix.horizontalAccuracy,"observed_at":formatter.string(from:fix.timestamp)]
        }]
    }

    func changePresence(_ samples: [CLLocation]? = nil) async {
        await guarded {
            if let visit, visit.status == "present" {
                self.visit = try await api.call("check-ins/" + visit.check_in_id + "/departure","PUT",body:movement(samples))
            } else if let route, route.status == "active" {
                if pendingArrival == nil {
                    var body = movement(samples)
                    body["route_id"] = route.route_id
                    pendingArrival = (body,UUID().uuidString)
                }
                guard let pendingArrival else { return }
                do {
                    visit = try await api.call("check-ins","POST",body:pendingArrival.body,key:pendingArrival.key)
                    self.pendingArrival = nil
                } catch let error as APIError {
                    if !error.retryable { self.pendingArrival = nil }
                    throw error
                }
                saveRoute(nil)
            }
            previousFix = nil
            try await loadShelter()
        }
    }

    func rate(_ level: Int) async {
        await guarded {
            guard let current = visit else { return }
            visit = try await api.call("check-ins/" + current.check_in_id + "/crowd-rating","PUT",body:["level":level])
            try await loadShelter()
        }
    }

    public func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        guard visible else { return }
        for fix in locations.sorted(by: { $0.timestamp < $1.timestamp }) {
            latest = fix
            guard !busy, let policy = drill?.policy, let sid = shelterID,
                  let point = shelters[sid]?.center else { continue }
            let leaving = visit?.status == "present"
            guard leaving || route?.status == "active" else { previousFix = nil; continue }
            let distance = fix.distance(from: CLLocation(latitude:point.lat,longitude:point.lon))
            let age = -fix.timestamp.timeIntervalSinceNow
            guard age >= -10, age <= policy.gps_max_age_seconds,
                  fix.horizontalAccuracy > 0, fix.horizontalAccuracy <= policy.gps_max_accuracy_m,
                  leaving ? distance - fix.horizontalAccuracy >= policy.departure_radius_m :
                    distance + fix.horizontalAccuracy <= policy.arrival_radius_m else {
                previousFix = nil
                continue
            }
            guard let first = previousFix, -first.timestamp.timeIntervalSinceNow <= policy.gps_max_age_seconds else {
                previousFix = fix
                continue
            }
            if fix.timestamp.timeIntervalSince(first.timestamp) >= policy.gps_min_sample_gap_seconds {
                previousFix = nil
                Task { await changePresence([first,fix]) }
                return
            }
        }
    }
}
