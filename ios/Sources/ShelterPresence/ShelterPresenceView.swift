import MapKit
import SwiftUI

@MainActor
public struct ShelterPresenceView: View {
    @ObservedObject private var session: ShelterSession
    @Environment(\.scenePhase) private var phase

    public init(session: ShelterSession) { self.session = session }

    public var body: some View {
        List {
            if let visit = session.visit {
                Section(visit.shelter_name) {
                    Text(visit.status == "present" ? "已報到" : "已離場")
                    if visit.status == "present" {
                        Button("我已離開") { Task { await session.changePresence() } }
                    }
                    if let rating = visit.rating_level {
                        Text("你的擁擠度評分為 \(rating) 級")
                    } else if let deadline = ISO8601DateFormatter().date(from: visit.rating_deadline),
                              Date() < deadline {
                        Text("現場擁擠程度（1 級最低，5 級最高）")
                        HStack {
                            ForEach(1...5, id: \.self) { level in
                                Button("\(level)") { Task { await session.rate(level) } }
                                    .buttonStyle(.bordered)
                                    .accessibilityLabel("擁擠度 \(level) 級")
                            }
                        }
                    }
                }
            }
            if let route = session.route, session.visit?.status != "present" {
                Section(route.shelter_name) {
                    if route.status == "active" {
                        let points = route.geometry.coordinates.compactMap { pair -> CLLocationCoordinate2D? in
                            guard pair.count == 2 else { return nil }
                            return .init(latitude: pair[1], longitude: pair[0])
                        }
                        Map {
                            MapPolyline(coordinates: points).stroke(.blue, lineWidth: 5)
                        }.frame(height: 240).id(route.route_id)
                        Text("步行約 \(Int(route.distance_m.rounded())) 公尺，約 \(Int(ceil(Double(route.duration_seconds) / 60))) 分鐘")
                        ForEach(route.warnings, id: \.self) { Text($0) }
                        Text(route.attribution).font(.caption)
                        Button("我已抵達") { Task { await session.changePresence() } }
                    } else if route.status == "reroute_required" {
                        Text("原路線需要更新，請從目前位置重新規劃。")
                    }
                }
            }
            if session.visit?.status != "present",
               session.route?.needsShelterReroute != true || session.manualRerouteID == session.route?.route_id {
                Button(session.route?.status == "reroute_required" ? "改往其他避難所" : "從目前位置規劃路線") {
                    Task { await session.plan() }
                }
            }
            if let info = session.occupancy {
                Section("場所統計") {
                    Text("App 已報到在場人數　\(info.active_app_users) 人")
                    if info.crowd_status == "paused" { Text("此場所目前暫停推薦") }
                    ForEach(1...5, id: \.self) { level in
                        LabeledContent("\(level) 級", value: "\(info.rating_counts["level_\(level)"] ?? 0) 票")
                    }
                }
            }
            if !session.message.isEmpty { Text(session.message).foregroundStyle(.red) }
        }
        .disabled(session.busy)
        .navigationTitle("避難所報到與分流")
        .task(id: phase) {
            session.setVisible(phase == .active)
            guard phase == .active else { return }
            repeat {
                await session.refresh()
                try? await Task.sleep(for: .seconds(session.pollSeconds))
            } while !Task.isCancelled
        }
        .onDisappear { session.setVisible(false) }
    }
}
