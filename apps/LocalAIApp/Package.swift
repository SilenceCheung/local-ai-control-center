// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "LocalAI",
    defaultLocalization: "en",
    platforms: [.macOS(.v15)],
    products: [
        .executable(name: "LocalAI", targets: ["LocalAI"])
    ],
    targets: [
        .executableTarget(
            name: "LocalAI",
            path: "Sources/LocalAI",
            swiftSettings: [.swiftLanguageMode(.v5)]
        ),
        .testTarget(
            name: "LocalAITests",
            dependencies: ["LocalAI"],
            path: "Tests/LocalAITests",
            swiftSettings: [.swiftLanguageMode(.v5)]
        )
    ]
)
