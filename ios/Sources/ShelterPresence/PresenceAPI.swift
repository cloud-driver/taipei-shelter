import CoreLocation
import Foundation

struct Point: Codable {
    let lat: Double
    let lon: Double

    var coordinate: CLLocationCoordinate2D { .init(latitude: lat, longitude: lon) }
}

struct Policy: Decodable {
    let arrival_radius_m, departure_radius_m, gps_max_accuracy_m: Double
    let gps_max_age_seconds, gps_min_sample_gap_seconds, route_poll_seconds: Double
}

struct Drill: Decodable {
    let event_id: String
    let policy: Policy
}

struct Shelter: Decodable {
    struct Entrance: Decodable { let location: Point; let verification: String }
    let shelter_id: String
    let location: Point?
    let entrance: Entrance?

    var center: Point? {
        entrance?.verification == "field_verified" ? entrance?.location : location
    }
}

struct ShelterPage: Decodable { let items: [Shelter]; let next_cursor: String? }
struct Visit: Decodable {
    let check_in_id, event_id, shelter_id, shelter_name, status, rating_deadline: String
    let rating_level: Int?
}
struct Presence: Decodable { let check_in: Visit? }
struct WalkingRoute: Decodable {
    struct Geometry: Decodable { let coordinates: [[Double]] }
    let route_id, event_id, shelter_id, shelter_name, status: String
    let reroute_reason: String?
    var needsShelterReroute: Bool {
        status == "reroute_required" && (reroute_reason == "shelter_crowded" || reroute_reason == "shelter_unavailable")
    }
    let check_in_id: String?
    let geometry: Geometry
    let distance_m: Double
    let duration_seconds: Int
    let warnings: [String]
    let attribution: String
}
struct Occupancy: Decodable {
    let active_app_users: Int
    let rating_counts: [String: Int]
    let crowd_status: String
}
struct APIError: Decodable, LocalizedError {
    var code: String? = nil
    let message: String
    var retryable: Bool {
        code == "REQUEST_IN_PROGRESS" || code == "RATE_LIMITED" || code == "SERVICE_UNAVAILABLE"
    }
    var errorDescription: String? { message }
}

struct PresenceAPI {
    let baseURL: URL
    let token: () async throws -> String
    var renew: ((String) async throws -> String)?
    var transport: URLSession = .shared

    func call<T: Decodable>(_ path: String, _ method: String = "GET",
                            query: [URLQueryItem] = [], body: [String: Any]? = nil,
                            key: String? = nil) async throws -> T {
        var components = URLComponents(url: baseURL.appendingPathComponent(path),
                                       resolvingAgainstBaseURL: false)
        components?.queryItems = query.isEmpty ? nil : query
        guard let url = components?.url, url.scheme == "https" else { throw URLError(.badURL) }
        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.httpMethod = method
        let bearer = try await token()
        request.setValue("Bearer " + bearer, forHTTPHeaderField: "Authorization")
        request.setValue(key, forHTTPHeaderField: "Idempotency-Key")
        if let body {
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        var didRefresh = false
        var didBackOff = false
        while true {
            let (data, response) = try await transport.data(for: request)
            guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
            if (200..<300).contains(http.statusCode) { return try JSONDecoder().decode(T.self, from: data) }
            let error = try JSONDecoder().decode(APIError.self, from: data)
            if http.statusCode == 401, !didRefresh, let renew {
                didRefresh = true
                let refreshed = try await renew(bearer)
                request.setValue("Bearer " + refreshed, forHTTPHeaderField: "Authorization")
                continue
            }
            guard !didBackOff, error.retryable else { throw error }
            didBackOff = true
            let delay = Int(http.value(forHTTPHeaderField: "Retry-After") ?? "") ?? 2
            try await Task.sleep(for: .seconds(max(1, delay)))
        }
    }
}
