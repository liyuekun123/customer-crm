// Native macOS Vision OCR for HEIC archives. Position/confidence retained.
// No customer identity is asserted by this raw extraction process.
#import <Foundation/Foundation.h>
#import <Vision/Vision.h>

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc < 2) { fprintf(stderr,"usage: exhibition_card_ocr SOURCE_DIR [LIMIT]\n"); return 2; }
        NSString *folder = [NSString stringWithUTF8String:argv[1]];
        NSInteger limit = argc >= 3 ? atol(argv[2]) : NSIntegerMax;
        NSError *error = nil;
        NSArray<NSString *> *names = [[[NSFileManager defaultManager]
            contentsOfDirectoryAtPath:folder error:&error] sortedArrayUsingComparator:
            ^NSComparisonResult(NSString *a, NSString *b) { return [a compare:b options:NSNumericSearch]; }];
        if (!names) { fprintf(stderr,"list error: %s\n",error.localizedDescription.UTF8String); return 2; }
        NSInteger number = 0;
        for (NSString *name in names) {
            if (![[name.pathExtension lowercaseString] isEqualToString:@"heic"]) continue;
            if (number >= limit) break;
            @autoreleasepool {
                number++;
                NSURL *url = [NSURL fileURLWithPath:[folder stringByAppendingPathComponent:name]];
                NSDate *started = [NSDate date];
                VNRecognizeTextRequest *request = [[VNRecognizeTextRequest alloc] init];
                request.recognitionLevel = VNRequestTextRecognitionLevelAccurate;
                request.usesLanguageCorrection = YES;
                request.automaticallyDetectsLanguage = YES;
                NSError *langError = nil;
                NSArray<NSString *> *supported = [request supportedRecognitionLanguagesAndReturnError:&langError] ?: @[];
                NSArray<NSString *> *preferred = @[@"en-US",@"zh-Hans",@"zh-Hant",@"ko-KR",@"tr-TR",@"ru-RU",@"fr-FR",@"de-DE",@"es-ES"];
                NSMutableArray<NSString *> *languages = [NSMutableArray array];
                for (NSString *lang in preferred) if ([supported containsObject:lang]) [languages addObject:lang];
                if (languages.count) request.recognitionLanguages = languages;
                VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithURL:url options:@{}];
                NSError *ocrError = nil;
                BOOL ok = [handler performRequests:@[request] error:&ocrError];
                NSMutableArray *lines = [NSMutableArray array];
                if (ok) for (VNRecognizedTextObservation *item in request.results) {
                    VNRecognizedText *best = [[item topCandidates:1] firstObject];
                    if (!best) continue;
                    CGRect b = item.boundingBox;
                    [lines addObject:@{@"text":best.string, @"confidence":@(best.confidence),
                        @"x":@(b.origin.x),@"y":@(b.origin.y),@"w":@(b.size.width),@"h":@(b.size.height)}];
                }
                NSDictionary *record = @{@"image":name,@"status":(ok?@"ocr_extracted":@"ocr_failed"),
                    @"lines":lines,@"recognition_languages":languages,
                    @"extraction_seconds":@(-[started timeIntervalSinceNow]),
                    @"error":(ok?@"":ocrError.localizedDescription ?: @"unknown")};
                NSData *data = [NSJSONSerialization dataWithJSONObject:record options:NSJSONWritingSortedKeys error:NULL];
                if (data) {
                    [[NSFileHandle fileHandleWithStandardOutput] writeData:data];
                    [[NSFileHandle fileHandleWithStandardOutput] writeData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]];
                }
                fprintf(stderr,"OCR %ld: %s lines=%lu %s\n",(long)number,name.UTF8String,
                    (unsigned long)lines.count,ok?"OK":"FAILED");
            }
        }
    }
    return 0;
}
