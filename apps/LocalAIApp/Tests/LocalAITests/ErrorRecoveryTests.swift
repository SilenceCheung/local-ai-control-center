import Foundation
import Testing
@testable import LocalAI

final class MockURLProtocol: URLProtocol {
    static var responses: [String: (Int, Data)] = [:]

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let path = request.url?.path ?? ""
        let (status, data) = Self.responses[path] ?? (404, Data("{}".utf8))
        let response = HTTPURLResponse(
            url: request.url!,
            statusCode: status,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

@Suite(.serialized)
struct ErrorRecoveryTests {
    private func client() -> APIClient {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [MockURLProtocol.self]
        return APIClient(sessionConfiguration: config)
    }

    private let health = Data(#"""
    {
        "backend":"ok",
        "runtime":{
            "status":"running","mode":"fast","process_alive":true,
            "http_healthy":true,"model_loaded":true,"draft_loaded":true
        },
        "api":{"ok":true},
        "ports":{"dashboard":8787,"api":8080}
    }
    """#.utf8)

    private let runtime = Data(#"""
    {
        "status":"running","mode":"fast","process_alive":true,
        "http_healthy":true,"target_model":"target","draft_model":"draft"
    }
    """#.utf8)

    private let snapshot = Data(#"{"samples":[],"memory_advisory":null}"#.utf8)

    @Test
    func decodingErrorIncludesEndpointAndMissingField() throws {
        struct RequiredPayload: Decodable { let requiredValue: String }
        do {
            _ = try JSONDecoder().decode(RequiredPayload.self, from: Data("{}".utf8))
            Issue.record("Expected decoding to fail")
        } catch {
            let detail = APIClient.describeDecodingError(error, path: "/api/example")
            #expect(detail.contains("/api/example"))
            #expect(detail.contains("requiredValue"))
        }
    }

    @Test
    @MainActor
    func successfulTickClearsStaleRuntimeError() async {
        MockURLProtocol.responses = [
            "/api/health": (200, health),
            "/api/runtime/status": (200, runtime),
            "/api/monitor/snapshot": (200, snapshot)
        ]
        let store = AppStore(client: client())
        store.lastError = "stale"

        await store.tick()

        #expect(store.backendReachable)
        #expect(store.lastError == nil)
        #expect(store.runtime.status == .running)
    }

    @Test
    @MainActor
    func schemaErrorDoesNotPretendBackendIsOffline() async {
        let incompleteRuntime = Data(#"""
        {
            "status":"running","mode":"fast","http_healthy":true
        }
        """#.utf8)
        MockURLProtocol.responses = [
            "/api/health": (200, health),
            "/api/runtime/status": (200, incompleteRuntime)
        ]
        let store = AppStore(client: client())

        await store.tick()

        #expect(store.backendReachable)
        #expect(store.lastError?.contains("/api/runtime/status") == true)
        #expect(store.lastError?.contains("processAlive") == true)
    }

    @Test
    @MainActor
    func dflashDoesNotInventHereticBeforeSnapshot() {
        let store = AppStore(client: client())
        #expect(store.resolvedRecipeId == nil)
        #expect(store.dflashSnapshotReady == false)
        #expect(store.dflashLoadState == .idle)
        #expect(store.alias.isEmpty)
        #expect(!store.alias.localizedCaseInsensitiveContains("heretic"))
    }

    @Test
    @MainActor
    func auxiliarySchemaErrorDoesNotPolluteRuntimePopover() async {
        MockURLProtocol.responses = [
            "/api/settings": (200, Data("{}".utf8))
        ]
        let store = AppStore(client: client())

        await store.refreshConfig()

        #expect(store.lastError == nil)
        #expect(store.pageError?.contains("/api/settings") == true)
    }
}
