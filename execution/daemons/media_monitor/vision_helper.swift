import Foundation
import Vision
import SensitiveContentAnalysis

struct Output: Encodable {
    let labels: [String]
    let text: String
    let person: Bool
    let sensitive: Bool?
    let doubtful: Bool
}

struct LocalVision {
    static func run() async {
        guard CommandLine.arguments.count == 2 else { exit(2) }
        let url = URL(fileURLWithPath: CommandLine.arguments[1])
        let classify = VNClassifyImageRequest()
        let recognize = VNRecognizeTextRequest()
        let humans = VNDetectHumanRectanglesRequest()
        let faces = VNDetectFaceRectanglesRequest()
        recognize.recognitionLevel = .accurate
        do {
            try VNImageRequestHandler(url: url).perform([classify, recognize, humans, faces])
            let observations = classify.results ?? []
            let labels = observations.filter { $0.confidence >= 0.2 }.map { $0.identifier }
            let text = (recognize.results ?? []).compactMap { $0.topCandidates(1).first?.string }.joined(separator: "\n")
            var sensitive: Bool? = nil
            if #available(macOS 14.0, *) {
                let analyzer = SCSensitivityAnalyzer()
                if analyzer.analysisPolicy != .disabled,
                   let result = try? await analyzer.analyzeImage(at: url) {
                    sensitive = result.isSensitive
                }
            }
            let output = Output(labels: labels, text: text,
                                person: !(humans.results ?? []).isEmpty || !(faces.results ?? []).isEmpty,
                                sensitive: sensitive,
                                doubtful: observations.first.map { $0.confidence < 0.25 } ?? true)
            let data = try JSONEncoder().encode(output)
            FileHandle.standardOutput.write(data)
        } catch {
            exit(1)
        }
    }
}

Task {
    await LocalVision.run()
    exit(0)
}
RunLoop.main.run()
