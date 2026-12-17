#!/usr/bin/env swift
// 画像ファイルから Vision OCR でテキストを抽出する。
//
// 使い方: swift ocr_image.swift <image>

import Foundation
import ImageIO
import Vision

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data(("エラー: " + message + "\n").utf8))
    exit(1)
}

let args = Array(CommandLine.arguments.dropFirst())
guard args.count == 1, args[0] != "-h", args[0] != "--help" else {
    print("使い方: swift ocr_image.swift <image>")
    exit(args.count == 1 ? 0 : 1)
}

let cwd = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let inputURL = URL(fileURLWithPath: args[0], relativeTo: cwd).standardizedFileURL
guard FileManager.default.fileExists(atPath: inputURL.path) else {
    fail("画像が見つかりません: \(inputURL.path)")
}
guard let source = CGImageSourceCreateWithURL(inputURL as CFURL, nil),
      let cgImage = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
    fail("画像を開けませんでした: \(inputURL.path)")
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["ja-JP", "en-US"]
request.usesLanguageCorrection = true

let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
do {
    try handler.perform([request])
} catch {
    fail("OCR に失敗しました: \(error.localizedDescription)")
}

guard let observations = request.results, !observations.isEmpty else {
    fail("画像からテキストを認識できませんでした: \(inputURL.path)")
}

// 上から下、同じ高さなら左から右の順に並べる
let sorted = observations.sorted { a, b in
    let ay = a.boundingBox.midY
    let by = b.boundingBox.midY
    if abs(ay - by) > 0.01 { return ay > by }
    return a.boundingBox.minX < b.boundingBox.minX
}
let text = sorted.compactMap { $0.topCandidates(1).first?.string }.joined(separator: "\n")
guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
    fail("画像からテキストを認識できませんでした: \(inputURL.path)")
}
print(text)
