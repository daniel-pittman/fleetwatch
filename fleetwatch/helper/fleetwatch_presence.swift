// fleetwatch-presence: a single local presence prompt and Secure Enclave signature.
// Exit codes: authenticationFailed=21 (-1), userCancel=22 (-2),
// userFallback=23 (-3), systemCancel=24 (-4), passcodeNotSet=25 (-5),
// biometryNotAvailable=26 (-6), biometryNotEnrolled=27 (-7),
// biometryLockout=28 (-8), appCancel=29 (-9), invalidContext=30 (-10),
// watchNotAvailable=31 (-11), notInteractive=32 (-1004); other errors=40.
// Positive codes are needed because process exit status is an unsigned byte.
import Foundation
import CryptoKit
import LocalAuthentication
import Security

func fail(_ error: Error) -> Never {
    let ns = error as NSError
    let mapped: [Int: Int32] = [-1: 21, -2: 22, -3: 23, -4: 24, -5: 25,
                                -6: 26, -7: 27, -8: 28, -9: 29, -10: 30,
                                -11: 31, -1004: 32]
    fputs("fleetwatch-presence: \(error.localizedDescription)\n", stderr)
    exit(ns.domain == LAError.errorDomain ? (mapped[ns.code] ?? 40) : 40)
}

func option(_ name: String) -> String? {
    guard let i = CommandLine.arguments.firstIndex(of: name), i + 1 < CommandLine.arguments.count else {
        return nil
    }
    return CommandLine.arguments[i + 1]
}

func decodeHex(_ hex: String) -> Data? {
    guard hex.count % 2 == 0 else { return nil }
    var result = Data()
    var index = hex.startIndex
    while index < hex.endIndex {
        let next = hex.index(index, offsetBy: 2)
        guard let byte = UInt8(hex[index..<next], radix: 16) else { return nil }
        result.append(byte)
        index = next
    }
    return result
}

func output(_ bytes: Data) {
    print(bytes.map { String(format: "%02x", $0) }.joined())
}

guard CommandLine.arguments.count > 1 else { exit(64) }
let verb = CommandLine.arguments[1]
if verb == "can-evaluate" {
    var error: NSError?
    guard LAContext().canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) else {
        fail(error ?? NSError(domain: "fleetwatch-presence", code: 40))
    }
    exit(0)
}
if verb == "keygen" {
    guard let path = option("--out") else { exit(64) }
    var cfError: Unmanaged<CFError>?
    guard let access = SecAccessControlCreateWithFlags(nil,
        kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        [.privateKeyUsage, .userPresence], &cfError) else {
        if let error = cfError?.takeRetainedValue() { fail(error) }
        fail(NSError(domain: "fleetwatch-presence", code: 40))
    }
    do {
        let key = try SecureEnclave.P256.Signing.PrivateKey(accessControl: access)
        let blob = key.dataRepresentation
        let descriptor = open(path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { throw CocoaError(.fileWriteUnknown) }
        defer { close(descriptor) }
        try blob.withUnsafeBytes { bytes in
            var written = 0
            while written < bytes.count {
                let count = write(descriptor, bytes.baseAddress!.advanced(by: written), bytes.count - written)
                if count <= 0 { throw CocoaError(.fileWriteUnknown) }
                written += count
            }
        }
        output(key.publicKey.rawRepresentation)
    } catch { fail(error) }
    exit(0)
}
if verb == "sign" {
    guard let reason = option("--reason"), !reason.isEmpty,
          let challengeHex = option("--challenge"), let challenge = decodeHex(challengeHex),
          let path = option("--key") else { exit(64) }
    let context = LAContext()
    let semaphore = DispatchSemaphore(value: 0)
    var accepted = false
    var evaluationError: Error?
    context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason) { ok, error in
        accepted = ok
        evaluationError = error
        semaphore.signal()
    }
    semaphore.wait()
    guard accepted else {
        fail(evaluationError ?? NSError(domain: "fleetwatch-presence", code: 40))
    }
    do {
        let blob = try Data(contentsOf: URL(fileURLWithPath: path))
        let key = try SecureEnclave.P256.Signing.PrivateKey(
            dataRepresentation: blob, authenticationContext: context)
        output(try key.signature(for: challenge).derRepresentation)
    } catch { fail(error) }
    exit(0)
}
exit(64)
