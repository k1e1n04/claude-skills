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

// 描画する画像の長辺の上限（px）。大きすぎると Vision が画像を読めず CRImageReaderError になる
let maxImageSide: CGFloat = 4096
// 失敗したときは解像度を下げて再試行する
let ocrScales: [CGFloat] = [3.0, 2.0, 1.2]

/// CoreGraphics で直接グレースケール描画する。PDFKit の thumbnail はページ画像を
/// キャッシュするため、数百ページの OCR でメモリが積み上がる。
func renderPage(_ page: CGPDFPage, scale: CGFloat) -> CGImage? {
    let box = page.getBoxRect(.mediaBox)
    guard box.width > 0, box.height > 0 else { return nil }
    // 90/270 度回転のページは縦横を入れ替える
    let rotated = abs(page.rotationAngle) % 180 == 90
    let pageSize = rotated ? CGSize(width: box.height, height: box.width) : box.size
    let effectiveScale = min(scale, maxImageSide / max(pageSize.width, pageSize.height))
    let width = Int((pageSize.width * effectiveScale).rounded())
    let height = Int((pageSize.height * effectiveScale).rounded())
    guard width > 0, height > 0,
          let context = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)
    else { return nil }
    context.setFillColor(gray: 1, alpha: 1)
    context.fill(CGRect(x: 0, y: 0, width: width, height: height))
    context.interpolationQuality = .high
    context.scaleBy(x: effectiveScale, y: effectiveScale)
    // getDrawingTransform は拡大しないので、等倍で回転・原点合わせだけさせて拡大は上で行う
    context.concatenate(page.getDrawingTransform(.mediaBox, rect: CGRect(origin: .zero, size: pageSize), rotate: 0, preserveAspectRatio: true))
    context.drawPDFPage(page)
    return context.makeImage()
}

func recognize(_ cgImage: CGImage) throws -> [VNRecognizedTextObservation] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ja-JP", "en-US"]
    request.usesLanguageCorrection = true
    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    try handler.perform([request])
    return request.results ?? []
}

/// OCR の結果。失敗時は最後のエラー内容を返す。
enum OCRResult {
    case text(String)
    case empty
    case failed(String)
}

func ocrText(from page: CGPDFPage) -> OCRResult {
    var lastError = "ページを画像に変換できませんでした"
    for scale in ocrScales {
        // ページごとに画像を解放し、メモリが積み上がって途中から全ページ失敗するのを防ぐ
        let result: OCRResult? = autoreleasepool {
            guard let cgImage = renderPage(page, scale: scale) else { return nil }
            do {
                let observations = try recognize(cgImage)
                return observations.isEmpty ? .empty : .text(joinObservations(observations))
            } catch {
                lastError = error.localizedDescription
                return nil
            }
        }
        if let result { return result }
    }
    return .failed(lastError)
}

func joinObservations(_ observations: [VNRecognizedTextObservation]) -> String {
    // 上から下、同じ高さなら左から右の順に並べる
    let sorted = observations.sorted { a, b in
        let ay = a.boundingBox.midY
        let by = b.boundingBox.midY
        if abs(ay - by) > 0.01 { return ay > by }
        return a.boundingBox.minX < b.boundingBox.minX
    }
    let lines = sorted.compactMap { $0.topCandidates(1).first?.string }
    return lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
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
var failedPages: [Int] = []
if !pagesToOCR.isEmpty {
    guard let cgDocument = CGPDFDocument(inputURL as CFURL) else {
        fail("OCR 用に PDF を開けませんでした: \(inputURL.path)")
    }
    for index in pagesToOCR.sorted() {
        printNote("OCR: \(index + 1)/\(pageCount) ページ目を認識中...")
        guard let page = cgDocument.page(at: index + 1) else { continue } // CGPDFDocument は 1 始まり
        switch ocrText(from: page) {
        case .text(let ocr) where !ocr.isEmpty:
            if forceOCR || ocr.count > pageTexts[index].count {
                pageTexts[index] = ocr
                ocrPages += 1
            }
        case .failed(let message):
            failedPages.append(index + 1)
            printError("\(index + 1) ページ目の OCR に失敗しました（解像度を下げて再試行済み）: \(message)")
        default:
            break
        }
    }
}
if !failedPages.isEmpty {
    let list = failedPages.count > 20
        ? failedPages.prefix(20).map(String.init).joined(separator: ", ") + " ほか"
        : failedPages.map(String.init).joined(separator: ", ")
    printError("OCR に失敗したページ: \(failedPages.count) ページ（\(list)）")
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
