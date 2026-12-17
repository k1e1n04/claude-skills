#!/usr/bin/env swift
// この Mac にインストールされている音声合成の声を JSON で出力する。
//
// 使い方: swift list_voices.swift

import AVFAudio
import Foundation

struct VoiceInfo: Codable {
    let name: String
    let identifier: String
    let language: String
    let quality: Int
    let gender: Int
    let traits: Int
}

let voices = AVSpeechSynthesisVoice.speechVoices().map { voice in
    VoiceInfo(
        name: voice.name,
        identifier: voice.identifier,
        language: voice.language,
        quality: Int(voice.quality.rawValue),
        gender: Int(voice.gender.rawValue),
        traits: Int(voice.voiceTraits.rawValue)
    )
}.sorted { a, b in
    if a.language != b.language { return a.language < b.language }
    if a.quality != b.quality { return a.quality > b.quality }
    if a.name != b.name { return a.name < b.name }
    return a.identifier < b.identifier
}

let encoder = JSONEncoder()
encoder.outputFormatting = [.prettyPrinted, .withoutEscapingSlashes]
let data = try encoder.encode(voices)
FileHandle.standardOutput.write(data)
FileHandle.standardOutput.write(Data("\n".utf8))
