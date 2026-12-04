import CoreLocation
import Foundation
import XCTest
@testable import ShelterPresence

private final class TestLocationManager: CLLocationManager {
    override var authorizationStatus: CLAuthorizationStatus { .denied }
}

private final class RerouteTransport: URLProtocol {
    static var onPlan: ((URLRequest) -> Void)?
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let url = request.url!
        var status = 200
        var json: [String: Any]
        switch url.path {
        case "/events/active":
            json = ["event_id":"drill", "policy":["arrival_radius_m":75, "departure_radius_m":120,
                "gps_max_accuracy_m":30, "gps_max_age_seconds":60, "gps_min_sample_gap_seconds":5,
                "route_poll_seconds":15]]
        case "/me/presence": json = ["check_in":NSNull()]
        case "/shelters": json = ["items":[], "next_cursor":NSNull()]
        case let path where path.hasSuffix("/occupancy"):
            json = ["active_app_users":3, "rating_counts":[:], "crowd_status":"reported"]
        default:
            let planning = url.path == "/routes"
            if planning { Self.onPlan?(request) }
            let old = url.path == "/routes/old"
            json = ["route_id":old ? "old" : "new", "event_id":"drill", "shelter_id":old ? "a" : "b",
                    "shelter_name":"場所", "status":old ? "reroute_required" : "active",
                    "reroute_reason":old ? "shelter_crowded" : "", "geometry":["coordinates":[]],
                    "distance_m":100, "duration_seconds":90, "warnings":[], "attribution":"OSM"]
            if planning && url.host == "failure.invalid" {
                status = 409
                json = ["code":"NO_ROUTE", "message":"無替代路線"]
            }
        }
        let response = HTTPURLResponse(url:url, statusCode:status, httpVersion:"HTTP/1.1",headerFields:nil)!
        client?.urlProtocol(self, didReceive:response, cacheStoragePolicy:.notAllowed)
        client?.urlProtocol(self, didLoad:try! JSONSerialization.data(withJSONObject:json))
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

final class ForegroundRerouteTests: XCTestCase {
    @MainActor
    private func exercise(host: String, fixAge: TimeInterval, expectPosts: Int, success: Bool,
                          viaPush: Bool = false) async {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [RerouteTransport.self]
        let transport = URLSession(configuration:config)
        let url = URL(string:"https://" + host)!
        let account = UUID().uuidString
        let session = ShelterSession(api: PresenceAPI(baseURL:url, token:{ "test" }, transport:transport),
                                     accountID:account, routeID:"old", manager:TestLocationManager())
        let posts = expectation(description:"one automatic replacement per old route")
        posts.isInverted = expectPosts == 0
        posts.assertForOverFulfill = true
        RerouteTransport.onPlan = { request in
            XCTAssertEqual(request.httpMethod,"POST")
            var data = request.httpBody ?? Data()
            if let stream = request.httpBodyStream {
                stream.open()
                defer { stream.close() }
                var buffer = [UInt8](repeating:0,count:512)
                var n = stream.read(&buffer,maxLength:512)
                while n > 0 {
                    data.append(contentsOf:buffer.prefix(n))
                    n = stream.read(&buffer,maxLength:512)
                }
            }
            let body = (try? JSONSerialization.jsonObject(with:data)) as? [String:Any]
            XCTAssertEqual(body?["previous_route_id"] as? String,"old")
            XCTAssertEqual(body?["origin"] as? [String:Double],["lat":25.04,"lon":121.53])
            XCTAssertNil(body?["destination_shelter_id"])
            posts.fulfill()
        }
        defer {
            session.setVisible(false)
            transport.invalidateAndCancel()
            RerouteTransport.onPlan = nil
            UserDefaults.standard.removeObject(forKey:"ShelterPresence.route." + url.absoluteString + "." + account)
            UserDefaults.standard.removeObject(forKey:"ShelterPresence.route." + url.absoluteString + "." + account + ".notifications")
        }
        await session.refresh() // background refresh must not send a replacement
        session.setVisible(true)
        session.latest = CLLocation(coordinate:.init(latitude:25.04,longitude:121.53), altitude:0,
                                    horizontalAccuracy:8, verticalAccuracy:10, timestamp:Date(timeIntervalSinceNow:-fixAge))
        if viaPush {
            session.handleNotification(["type":"route_changed", "notification_id":UUID().uuidString,
                                        "event_id":"drill","route_id":"old"])
            for _ in 0..<100 where session.route?.route_id != "new" || session.busy {
                try? await Task.sleep(for:.milliseconds(20))
            }
            XCTAssertEqual(session.route?.route_id,"new")
        } else {
            await session.refresh()
        }
        await session.refresh() // another poll after success or failure
        await fulfillment(of:[posts],timeout:0.5)
        XCTAssertEqual(session.route?.route_id, success ? "new" : "old")
        XCTAssertEqual(session.manualRerouteID, success ? nil : "old")
    }

    func testForegroundPollReplacesPausedShelter() async {
        await exercise(host:"success.invalid",fixAge:0,expectPosts:1,success:true)
    }
    func testPushRechecksRouteAndReplacesPausedShelter() async {
        await exercise(host:"push.invalid",fixAge:0,expectPosts:1,success:true,viaPush:true)
    }
    func testFailedReplacementFallsBackToManual() async {
        await exercise(host:"failure.invalid",fixAge:0,expectPosts:1,success:false)
    }
    func testStaleLocationFallsBackWithoutSending() async {
        await exercise(host:"stale.invalid",fixAge:120,expectPosts:0,success:false)
    }
}
