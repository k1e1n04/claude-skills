#!/usr/bin/env swift
// PDF からテキストを抽出する。テキスト層が無いスキャン PDF は Vision OCR に自動で切り替える。
//
// 使い方:
//   swift extract_pdf.swift <input.pdf> [-o output.txt] [--ocr | --no-ocr]

import AppKit
import Foundation
import PDFKit
import Vision

func printError(_ message: String) {
    FileHandle.standardError.write(Data(("エラー: " + message + "\n").utf8))
}

func printNote(_ message: String) {
    FileHandle.standardError.write(Data((message + "\n").utf8))
}

func fail(_ message: String) -> Never {
    printError(message)
    exit(1)
}

func usage() -> Never {
    let text = """
    使い方: swift extract_pdf.swift <input.pdf> [-o output.txt] [--ocr | --no-ocr]

      -o, --output <path>  抽出結果をファイルに書き出す（省略時は標準出力）
      --ocr                全ページを OCR する（テキスト層がある場合も OCR 結果が長ければそちらを採用）
      --no-ocr             スキャン PDF でも OCR しない
      -h, --help           このヘルプを表示する
    """
    print(text)
    exit(0)
}

struct Options {
    var input: String = ""
    var output: String?
    var ocrMode: String = "auto" // auto | force | off
}

func parseArguments() -> Options {
    var opts = Options()
    var hasInput = false
    let args = Array(CommandLine.arguments.dropFirst())
    var i = 0
    while i < args.count {
        let arg = args[i]
        switch arg {
        case "-h", "--help":
            usage()
        case "-o", "--output":
            i += 1
            guard i < args.count else { fail("\(arg) には出力ファイルパスが必要です") }
            opts.output = args[i]
        case "--ocr":
            opts.ocrMode = "force"
        case "--no-ocr":
            opts.ocrMode = "off"
        default:
            if arg.hasPrefix("-") {
                fail("不明なオプションです: \(arg)")
            }
            guard !hasInput else { fail("入力 PDF は1つだけ指定してください") }
            opts.input = arg
            hasInput = true
        }
        i += 1
    }
    if !hasInput {
        usage()
    }
    return opts
}

func ocrText(from page: PDFPage) -> String? {
    let bounds = page.bounds(for: .mediaBox)
    guard bounds.width > 0, bounds.height > 0 else { return nil }

    // 小さい文字も認識できるよう 3 倍の解像度で描画する
    let image = page.thumbnail(of: NSSize(width: bounds.width * 3.0, height: bounds.height * 3.0), for: .mediaBox)
    var rect = CGRect(origin: .zero, size: image.size)
    guard let cgImage = image.cgImage(forProposedRect: &rect, context: nil, hints: nil) else {
        return nil
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ja-JP", "en-US"]
    request.usesLanguageCorrection = true

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        printError("OCR に失敗しました: \(error.localizedDescription)")
        return nil
    }

    guard let observations = request.results, !observations.isEmpty else { return nil }
    // 上から下、同じ高さなら左から右の順に並べる
    let sorted = observations.sorted { a, b in
        let ay = a.boundingBox.midY
        let by = b.boundingBox.midY
        if abs(ay - by) > 0.01 { return ay > by }
        return a.boundingBox.minX < b.boundingBox.minX
    }
    let lines = sorted.compactMap { $0.topCandidates(1).first?.string }
    let text = lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
    return text.isEmpty ? nil : text
}

let opts = parseArguments()

let cwd = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let inputURL = URL(fileURLWithPath: opts.input, relativeTo: cwd).standardizedFileURL
guard FileManager.default.fileExists(atPath: inputURL.path) else {
    fail("PDF が見つかりません: \(inputURL.path)")
}

guard let document = PDFDocument(url: inputURL) else {
    fail("PDF を開けませんでした（PDF でないか、壊れている可能性があります）: \(inputURL.path)")
}
if document.isLocked {
    fail("パスワードで保護された PDF です。ロックを解除した PDF を用意してください: \(inputURL.path)")
}

let pageCount = document.pageCount
guard pageCount > 0 else {
    fail("ページが 1 ページもない PDF です: \(inputURL.path)")
}

var pageTexts: [String] = []
pageTexts.reserveCapacity(pageCount)
for index in 0..<pageCount {
    guard let page = document.page(at: index) else {
        pageTexts.append("")
        continue
    }
    let text = page.string ?? ""
    pageTexts.append(text.trimmingCharacters(in: .whitespacesAndNewlines))
}

let initialChars = pageTexts.reduce(0) { $0 + $1.count }
let forceOCR = opts.ocrMode == "force"
let ocrDisabled = opts.ocrMode == "off"

// OCR 対象を決める。既定 (auto) では、文書全体の文字が極端に少ないときだけ
// テキストがほとんど無いページを OCR する（通常の PDF の図版ページを誤って OCR しないため）。
var pagesToOCR = Set<Int>()
if forceOCR {
    pagesToOCR = Set(0..<pageCount)
} else if !ocrDisabled {
    let autoThreshold = max(80, pageCount * 30)
    if initialChars < autoThreshold {
        for (index, text) in pageTexts.enumerated() where text.count < 30 {
            pagesToOCR.insert(index)
        }
    }
}

var ocrPages = 0
if !pagesToOCR.isEmpty {
    for index in pagesToOCR.sorted() {
        printNote("OCR: \(index + 1)/\(pageCount) ページ目を認識中...")
        guard let page = document.page(at: index), let ocr = ocrText(from: page) else { continue }
        if forceOCR || ocr.count > pageTexts[index].count {
            pageTexts[index] = ocr
            ocrPages += 1
        }
    }
}

let totalChars = pageTexts.reduce(0) { $0 + $1.count }
guard totalChars > 0 else {
    let hint = ocrDisabled ? "--ocr を付けて再実行するか、" : ""
    fail("テキストを抽出できませんでした（画像のみの PDF で OCR でも文字が取れない可能性があります）。\(hint)テキスト層のある PDF を用意してください: \(inputURL.path)")
}

var method = "text"
if ocrPages > 0 {
    method = ocrPages == pagesToOCR.count && initialChars < max(80, pageCount * 30) ? "ocr" : "text+ocr"
}

var lines: [String] = []
lines.append("<!-- source: \(inputURL.lastPathComponent) | type: pdf | pages: \(pageCount) | chars: \(totalChars) | method: \(method) | ocr_pages: \(ocrPages) -->")
for (index, text) in pageTexts.enumerated() {
    lines.append("<!-- page \(index + 1) -->")
    if !text.isEmpty {
        lines.append(text)
    }
    lines.append("")
}
let output = lines.joined(separator: "\n")

if let outputPath = opts.output {
    let outputURL = URL(fileURLWithPath: outputPath, relativeTo: cwd).standardizedFileURL
    do {
        try FileManager.default.createDirectory(at: outputURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try output.write(to: outputURL, atomically: true, encoding: .utf8)
    } catch {
        fail("出力ファイルを書き込めませんでした: \(outputURL.path) (\(error.localizedDescription))")
    }
} else {
    print(output)
}

let methodLabel: String
switch method {
case "ocr": methodLabel = "OCR"
case "text+ocr": methodLabel = "PDFKit テキスト + OCR"
default: methodLabel = "PDFKit テキスト"
}
printNote("抽出完了: 種類=pdf / \(pageCount) ページ / \(totalChars) 文字 / 方法: \(methodLabel) / OCR: \(ocrPages) ページ")
