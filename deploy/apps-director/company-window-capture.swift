import CoreGraphics
import Foundation
import ScreenCaptureKit

@available(macOS 15.0, *)
@main
struct CompanyWindowCapture {
    static func main() async throws {
        let args = CommandLine.arguments
        if args == [args[0], "--request-permission"] {
            print(CGRequestScreenCaptureAccess() ? "Screen recording permission ready" : "Allow screen recording in System Settings and reopen the terminal")
            return
        }
        guard args.count == 4, !args[1].isEmpty, !args[2].isEmpty,
              CGPreflightScreenCaptureAccess() else {
            throw CaptureError.unavailable
        }
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        let windows = content.windows.filter {
            $0.owningApplication?.bundleIdentifier == args[1] &&
                ($0.title == args[2] || ($0.owningApplication?.bundleIdentifier == "com.apple.TextEdit" &&
                  $0.title == args[2] + ".txt"))
        }
        guard windows.count == 1, let window = windows.first else {
            throw CaptureError.unavailable
        }
        let configuration = SCStreamConfiguration()
        configuration.width = 1280
        configuration.height = min(1920, max(2, Int(1280 * window.frame.height / max(1, window.frame.width)) / 2 * 2))
        configuration.minimumFrameInterval = CMTime(value: 1, timescale: 20)
        configuration.capturesAudio = false
        let recording = SCRecordingOutputConfiguration()
        recording.outputURL = URL(fileURLWithPath: args[3])
        recording.outputFileType = .mov
        let filter = SCContentFilter(desktopIndependentWindow: window)
        let stream = SCStream(filter: filter, configuration: configuration, delegate: nil)
        let delegate = Completion()
        let output = SCRecordingOutput(configuration: recording, delegate: delegate)
        try stream.addRecordingOutput(output)
        try await stream.startCapture()
        try await Task.sleep(for: .seconds(10))
        try await stream.stopCapture()
        for try await finished in delegate.events {
            try finished.get()
            return
        }
        throw CaptureError.unavailable
    }
}

enum CaptureError: Error { case unavailable }

@available(macOS 15.0, *)
final class Completion: NSObject, SCRecordingOutputDelegate {
    let (events, continuation) = AsyncStream<Result<Void, Error>>.makeStream()

    func recordingOutputDidFinishRecording(_ recordingOutput: SCRecordingOutput) {
        continuation.yield(.success(()))
        continuation.finish()
    }

    func recordingOutput(_ recordingOutput: SCRecordingOutput, didFailWithError error: Error) {
        continuation.yield(.failure(error))
        continuation.finish()
    }
}
