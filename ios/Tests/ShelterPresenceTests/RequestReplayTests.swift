import Foundation
import XCTest
@testable import ShelterPresence

private final class LoginTransport: URLProtocol {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let accepted = request.value(forHTTPHeaderField: "Authorization") == "Bearer refreshed"
        let status = accepted ? 201 : 401
        let payload = accepted
            ? ["key": request.value(forHTTPHeaderField: "Idempotency-Key") ?? "",
               "method": request.httpMethod ?? ""]
            : ["code": "SESSION_EXPIRED", "message": "Expired"]
        let response = HTTPURLResponse(url: request.url!, statusCode: status,
                                       httpVersion: "HTTP/1.1", headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: try! JSONEncoder().encode(payload))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

final class RequestReplayTests: XCTestCase {
    func testReplaysOriginalCheckInOnceAfterUnauthorized() async throws {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [LoginTransport.self]
        let transport = URLSession(configuration: config)
        defer { transport.invalidateAndCancel() }
        var renewals = 0
        let api = PresenceAPI(baseURL: URL(string: "https://test.invalid/api/v1")!,
                              token: { "expired" }, renew: { rejected in
            XCTAssertEqual(rejected, "expired")
            renewals += 1
            return "refreshed"
        }, transport: transport)
        let key = UUID().uuidString
        let result: [String: String] = try await api.call("check-ins", "POST",
            body: ["route_id": UUID().uuidString, "method": "manual"], key: key)
        XCTAssertEqual(result["method"], "POST")
        XCTAssertEqual(result["key"], key)
        XCTAssertEqual(renewals, 1)
    }
}
