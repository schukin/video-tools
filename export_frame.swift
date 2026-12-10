// Export the first or last frame of videos as PNGs next to each video.
//
//   swiftc -O export_frame.swift -o export_frame
//   ./export_frame first <video> [...]
//   ./export_frame last <video> [...]
//
// Writes "<name> first frame.png" / "<name> last frame.png" in the video's
// folder, adding " 2", " 3"... instead of overwriting. Prints each PNG's path.
//
// Uses AVFoundation rather than ffmpeg so frames come out the way QuickTime
// shows them: rotation applied, HDR tone-mapped to SDR, color profile embedded.
// Normally installed as Finder Quick Actions by quick_actions.py.

import AVFoundation
import Foundation
import ImageIO
import UniformTypeIdentifiers

enum Which: String {
    case first, last
}

struct ExportError: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

func frameImage(of url: URL, _ which: Which) async throws -> CGImage {
    let asset = AVURLAsset(url: url)
    guard let track = try await asset.loadTracks(withMediaType: .video).first else {
        throw ExportError("no video track")
    }
    let (range, minFrameDuration) = try await track.load(.timeRange, .minFrameDuration)
    let generator = AVAssetImageGenerator(asset: asset)
    generator.appliesPreferredTrackTransform = true
    // Exact times only. Any tolerance lets AVFoundation return the nearest
    // keyframe instead, which for "last" is often the first frame of the clip.
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero

    let time: CMTime
    switch which {
    case .first:
        time = range.start
    case .last:
        // The last frame is the one on screen just before the track ends:
        // step back half a frame (or 1 ms if the frame duration is unknown).
        let step = minFrameDuration.isValid && minFrameDuration > .zero
            ? CMTimeMultiplyByRatio(minFrameDuration, multiplier: 1, divisor: 2)
            : CMTime(value: 1, timescale: 1000)
        time = CMTimeMaximum(range.start, range.end - step)
    }
    return try await generator.image(at: time).image
}

/// "<dir>/<stem> first frame.png", or "... first frame 2.png" etc. if taken.
func outputURL(for video: URL, _ which: Which) -> URL {
    let dir = video.deletingLastPathComponent()
    let base = "\(video.deletingPathExtension().lastPathComponent) \(which.rawValue) frame"
    var candidate = dir.appendingPathComponent("\(base).png")
    var n = 2
    while FileManager.default.fileExists(atPath: candidate.path) {
        candidate = dir.appendingPathComponent("\(base) \(n).png")
        n += 1
    }
    return candidate
}

func writePNG(_ image: CGImage, to url: URL) throws {
    guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
        throw ExportError("can't create \(url.lastPathComponent)")
    }
    CGImageDestinationAddImage(dest, image, nil)
    guard CGImageDestinationFinalize(dest) else {
        throw ExportError("can't write \(url.lastPathComponent)")
    }
}

let args = Array(CommandLine.arguments.dropFirst())
guard args.count >= 2, let which = Which(rawValue: args[0]) else {
    FileHandle.standardError.write("usage: export_frame first|last <video> [...]\n".data(using: .utf8)!)
    exit(2)
}

var failures = 0
for path in args.dropFirst() {
    let video = URL(fileURLWithPath: path)
    do {
        let image = try await frameImage(of: video, which)
        let out = outputURL(for: video, which)
        try writePNG(image, to: out)
        print(out.path)
    } catch {
        FileHandle.standardError.write("\(video.lastPathComponent): \(error.localizedDescription)\n".data(using: .utf8)!)
        failures += 1
    }
}
exit(failures == 0 ? 0 : 1)
