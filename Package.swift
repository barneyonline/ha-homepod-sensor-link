// swift-tools-version: 5.9
import PackageDescription

// Let CodeQL autobuild the same unsigned helper as scripts/build_macos_homekit.sh.
let package = Package(
    name: "HomeKitExport",
    platforms: [.macOS(.v13)],
    targets: [
        .executableTarget(
            name: "HomeKitExport",
            path: "scripts/macos_homekit",
            exclude: ["HomeKitExport.entitlements"],
            sources: ["HomeKitExport.swift"]
        )
    ]
)
