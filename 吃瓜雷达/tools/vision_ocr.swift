import Foundation
import Vision

// 用法: vision_ocr <图片路径>
// 输出: 逐行文本（支持简体中文、繁体中文与英文，保留 EXIF 方向并按从上到下顺序输出）
func writeStderr(_ message: String) {
    if let data = (message + "\n").data(using: .utf8) {
        FileHandle.standardError.write(data)
    }
}

guard CommandLine.arguments.count > 1 else {
    writeStderr("usage: vision_ocr <image>")
    exit(1)
}

let path = CommandLine.arguments[1]
guard FileManager.default.fileExists(atPath: path) else {
    writeStderr("image file not found: \(path)")
    exit(2)
}

var callbackError: Error?
var lines: [String] = []

let request = VNRecognizeTextRequest { req, error in
    if let error = error {
        callbackError = error
        return
    }
    guard let results = req.results as? [VNRecognizedTextObservation] else { return }

    struct TextBlock {
        let text: String
        let box: CGRect
    }

    struct TextRow {
        var items: [TextBlock]
        var sumMidY: CGFloat
        var sumHeight: CGFloat

        var avgMidY: CGFloat { sumMidY / CGFloat(items.count) }
        var avgHeight: CGFloat { sumHeight / CGFloat(items.count) }
    }

    var blocks: [TextBlock] = []
    blocks.reserveCapacity(results.count)
    for observation in results {
        if let candidate = observation.topCandidates(1).first {
            let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if !text.isEmpty {
                blocks.append(TextBlock(text: text, box: observation.boundingBox))
            }
        }
    }

    // 先按中心 Y 降序（严格弱序），再按行高阈值聚类为视觉行，行内按 X 升序
    blocks.sort { a, b in
        if a.box.midY != b.box.midY {
            return a.box.midY > b.box.midY
        }
        return a.box.minX < b.box.minX
    }

    var rows: [TextRow] = []
    for block in blocks {
        var matchedIndex: Int?
        var bestDelta = CGFloat.greatestFiniteMagnitude
        for idx in rows.indices {
            let row = rows[idx]
            let threshold = max(0.008, min(block.box.height, row.avgHeight) * 0.6)
            let delta = abs(block.box.midY - row.avgMidY)
            if delta <= threshold && delta < bestDelta {
                bestDelta = delta
                matchedIndex = idx
            }
        }
        if let idx = matchedIndex {
            rows[idx].items.append(block)
            rows[idx].sumMidY += block.box.midY
            rows[idx].sumHeight += block.box.height
        } else {
            rows.append(TextRow(items: [block], sumMidY: block.box.midY, sumHeight: block.box.height))
        }
    }

    rows.sort { $0.avgMidY > $1.avgMidY }
    for var row in rows {
        row.items.sort { $0.box.minX < $1.box.minX }
        lines.append(row.items.map { $0.text }.joined(separator: " "))
    }
}

request.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true

let handler = VNImageRequestHandler(url: URL(fileURLWithPath: path), options: [:])
do {
    try handler.perform([request])
} catch {
    writeStderr("vision ocr error: \(error.localizedDescription)")
    exit(3)
}

if let error = callbackError {
    writeStderr("vision ocr error: \(error.localizedDescription)")
    exit(3)
}

for line in lines {
    print(line)
}
