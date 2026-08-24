import Foundation

struct APIError: LocalizedError {
    enum Kind: Equatable {
        case transport
        case http
        case decoding
        case request
    }

    var status: Int
    var path: String
    var kind: Kind
    var message: String
    var errorDescription: String? { message }
    var isReachabilityFailure: Bool { kind == .transport || status == 0 }
}

actor APIClient {
    var baseURL: URL
    private let session: URLSession
    private let decoder: JSONDecoder
    private let encoder: JSONEncoder

    init(
        host: String = "127.0.0.1",
        port: Int = 8787,
        sessionConfiguration: URLSessionConfiguration? = nil
    ) {
        self.baseURL = URL(string: "http://\(host):\(port)")!
        let cfg = sessionConfiguration ?? URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 330
        cfg.timeoutIntervalForResource = 330
        cfg.waitsForConnectivity = false
        self.session = URLSession(configuration: cfg)
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        self.decoder = d
        let e = JSONEncoder()
        e.keyEncodingStrategy = .convertToSnakeCase
        self.encoder = e
    }

    func get<T: Decodable>(_ path: String) async throws -> T {
        try await send(path, method: "GET", body: Optional<Data>.none)
    }

    func post<T: Decodable, B: Encodable>(_ path: String, body: B? = nil) async throws -> T {
        let data = try body.map { try encoder.encode($0) }
        return try await send(path, method: "POST", body: data)
    }

    func post<T: Decodable>(_ path: String) async throws -> T {
        try await send(path, method: "POST", body: nil)
    }

    func put<T: Decodable, B: Encodable>(_ path: String, body: B) async throws -> T {
        try await send(path, method: "PUT", body: try encoder.encode(body))
    }

    func reachable() async -> Bool {
        do {
            let _: HealthResponse = try await get("/api/health")
            return true
        } catch {
            return false
        }
    }

    private func send<T: Decodable>(_ path: String, method: String, body: Data?) async throws -> T {
        guard let url = URL(string: path, relativeTo: baseURL)?.absoluteURL else {
            throw APIError(status: 0, path: path, kind: .request, message: "Invalid path \(path)")
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body {
            req.httpBody = body
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let data: Data
        let resp: URLResponse
        do {
            (data, resp) = try await session.data(for: req)
        } catch {
            throw APIError(
                status: 0,
                path: path,
                kind: .transport,
                message: "Control plane request failed at \(path): \(error.localizedDescription)"
            )
        }
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        if status == 0 {
            throw APIError(
                status: 0,
                path: path,
                kind: .transport,
                message: "Control plane is not reachable at \(baseURL.absoluteString)"
            )
        }
        if status >= 400 {
            throw APIError(
                status: status,
                path: path,
                kind: .http,
                message: Self.extractMessage(data, status: status)
            )
        }
        do {
            return try decoder.decode(T.self, from: data)
        } catch {
            throw APIError(
                status: status,
                path: path,
                kind: .decoding,
                message: Self.describeDecodingError(error, path: path)
            )
        }
    }

    static func describeDecodingError(_ error: Error, path: String) -> String {
        guard let decodingError = error as? DecodingError else {
            return "Unexpected response from \(path): \(error.localizedDescription)"
        }

        let description: String
        switch decodingError {
        case .keyNotFound(let key, let context):
            description = "missing required field \(codingPath(context.codingPath, final: key))"
        case .valueNotFound(_, let context):
            description = "missing value at \(codingPath(context.codingPath))"
        case .typeMismatch(let type, let context):
            description = "expected \(String(describing: type)) at \(codingPath(context.codingPath))"
        case .dataCorrupted(let context):
            description = "invalid data at \(codingPath(context.codingPath))"
        @unknown default:
            description = error.localizedDescription
        }
        return "Unexpected response from \(path): \(description)."
    }

    private static func codingPath(_ path: [CodingKey], final: CodingKey? = nil) -> String {
        let keys = path.map(\.stringValue) + [final?.stringValue].compactMap { $0 }
        return keys.isEmpty ? "response body" : keys.joined(separator: ".")
    }

    private static func extractMessage(_ data: Data, status: Int) -> String {
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if let detail = obj["detail"] as? String { return detail }
            if let err = obj["error"] as? [String: Any],
               let msg = err["message"] as? String { return msg }
            if let arr = obj["detail"] as? [[String: Any]] {
                return arr.compactMap { $0["msg"] as? String }.joined(separator: "; ")
            }
        }
        return "HTTP \(status)"
    }
}
