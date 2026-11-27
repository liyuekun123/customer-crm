// Local-only macOS Vision text extraction for archived exhibition HEIC photos.
// Text extraction is not identity verification: every line retains its position
// and confidence for review before customer-specific CRM mutations.
import Foundation
import Vision

let argv = Array(CommandLine.arguments.dropFirst())
guard let root = argv.first else {
    fputs("usage: swift exhibition_card_ocr.swift SOURCE_DIR [--limit N]\n", stderr)
    exit(2)
}
let maxFiles: Int = {
    if let i = argv.firstIndex(of: "--limit"), i + 1 < argv.count {
        return Int(argv[i + 1]) ?? Int.max
    }
    return Int.max
}()
let fm = FileManager.default
let names = (try fm.contentsOfDirectory(atPath: root))
    .filter { $0.lowercased().hasSuffix(".heic") }
    .sorted { a, b in
        let digits = CharacterSet.decimalDigits
        let av = Int(String(a.unicodeScalars.filter { digits.contains($0) })) ?? 0
        let bv = Int(String(b.unicodeScalars.filter { digits.contains($0) })) ?? 0
        return av == bv ? a < b : av < bv
    }

func emit(_ record: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: record, options: [.sortedKeys]),
       let line = String(data: data, encoding: .utf8) {
        print(line)
        fflush(stdout)
    }
}

var i = 0
for name in names.prefix(maxFiles) {
    i += 1
    let url = URL(fileURLWithPath: root).appendingPathComponent(name)
    let started = Date()
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.automaticallyDetectsLanguage = true
    let supported = (try? request.supportedRecognitionLanguages()) ?? []
    let requested = ["en-US", "zh-Hans", "zh-Hant", "ko-KR", "tr-TR", "ru-RU", "fr-FR", "de-DE", "es-ES"]
    let languages = requested.filter { supported.contains($0) }
    if !languages.isEmpty { request.recognitionLanguages = languages }
    do {
        try VNImageRequestHandler(url: url, options: [:]).perform([request])
        let observations = request.results ?? []
        let lines: [[String: Any]] = observations.compactMap { item in
            guard let best = item.topCandidates(1).first else { return nil }
            let b = item.boundingBox
            return ["text": best.string,
                    "confidence": Double(best.confidence),
                    "x": Double(b.origin.x), "y": Double(b.origin.y),
                    "w": Double(b.width), "h": Double(b.height)]
        }
        emit(["image": name, "status": "ocr_extracted", "lines": lines,
              "recognition_languages": languages,
              "extraction_seconds": Date().timeIntervalSince(started)])
        fputs("OCR \(i)/\(min(maxFiles, names.count)): \(name) lines=\(lines.count)\n", stderr)
    } catch {
        emit(["image": name, "status": "ocr_failed", "error": String(describing: error),
              "lines": []])
        fputs("OCR FAILED \(name): \(error)\n", stderr)
    }
}
