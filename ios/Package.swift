// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "ShelterPresence",
    platforms: [.iOS(.v17)],
    products: [.library(name: "ShelterPresence", targets: ["ShelterPresence"])],
    targets: [
        .target(name: "ShelterPresence"),
        .testTarget(name: "ShelterPresenceTests", dependencies: ["ShelterPresence"])
    ]
)
