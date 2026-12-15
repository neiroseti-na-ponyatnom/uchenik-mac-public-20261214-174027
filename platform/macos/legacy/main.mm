// macOS 12: системный CoreAudio/AVAudioEngine; код BlackHole не включается.
#import <Foundation/Foundation.h>
#import <AVFAudio/AVFAudio.h>
#import <CoreAudio/CoreAudio.h>
#import <AudioUnit/AudioUnit.h>
#import <AppKit/AppKit.h>
#import <ImageIO/ImageIO.h>
#include <dlfcn.h>
#include <cmath>
#include <atomic>
#include <csignal>
#include <cstdio>
#include <mutex>
#include <thread>
#include <unistd.h>
#include <vector>

static void Check(OSStatus status) {
    if (status != noErr) @throw [NSException exceptionWithName:@"CoreAudio" reason:@"COREAUDIO_FAILED" userInfo:nil];
}
static AudioObjectPropertyAddress Address(AudioObjectPropertySelector selector,
                                         AudioObjectPropertyScope scope = kAudioObjectPropertyScopeGlobal) {
    return {selector, scope, kAudioObjectPropertyElementMain};
}
static NSString *StringProperty(AudioObjectID device, AudioObjectPropertySelector selector) {
    auto address = Address(selector);
    CFStringRef value = nullptr;
    UInt32 bytes = sizeof(value);
    if (AudioObjectGetPropertyData(device, &address, 0, nullptr, &bytes, &value) != noErr || !value) return @"";
    return CFBridgingRelease(value);
}
static std::vector<AudioDeviceID> Devices() {
    auto address = Address(kAudioHardwarePropertyDevices);
    UInt32 bytes = 0;
    Check(AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &address, 0, nullptr, &bytes));
    std::vector<AudioDeviceID> result(bytes / sizeof(AudioDeviceID));
    Check(AudioObjectGetPropertyData(kAudioObjectSystemObject, &address, 0, nullptr, &bytes, result.data()));
    return result;
}
static AudioDeviceID ByUID(NSString *uid) {
    for (auto device : Devices()) if ([StringProperty(device, kAudioDevicePropertyDeviceUID) isEqual:uid]) return device;
    return kAudioObjectUnknown;
}
static UInt32 Channels(AudioDeviceID device, AudioObjectPropertyScope scope) {
    auto address = Address(kAudioDevicePropertyStreamConfiguration, scope);
    UInt32 bytes = 0;
    if (AudioObjectGetPropertyDataSize(device, &address, 0, nullptr, &bytes) != noErr) return 0;
    std::vector<unsigned char> data(bytes);
    if (AudioObjectGetPropertyData(device, &address, 0, nullptr, &bytes, data.data()) != noErr) return 0;
    auto list = reinterpret_cast<AudioBufferList *>(data.data());
    UInt32 count = 0;
    for (UInt32 i = 0; i < list->mNumberBuffers; ++i) count += list->mBuffers[i].mNumberChannels;
    return count;
}
static AudioDeviceID BlackHole() {
    for (auto device : Devices()) {
        // Только официальный 2ch-драйвер; не похожее имя микрофона или произвольный вход.
        if ([StringProperty(device, kAudioDevicePropertyDeviceUID) isEqual:@"BlackHole2ch_UID"]
            && [StringProperty(device, kAudioObjectPropertyName) isEqual:@"BlackHole 2ch"]
            && Channels(device, kAudioDevicePropertyScopeInput) == 2
            && Channels(device, kAudioDevicePropertyScopeOutput) == 2) return device;
    }
    return kAudioObjectUnknown;
}
static AudioDeviceID DefaultOutput() {
    auto address = Address(kAudioHardwarePropertyDefaultOutputDevice);
    AudioDeviceID device = kAudioObjectUnknown;
    UInt32 bytes = sizeof(device);
    Check(AudioObjectGetPropertyData(kAudioObjectSystemObject, &address, 0, nullptr, &bytes, &device));
    return device;
}
static void SetOutput(AudioDeviceID device) {
    auto address = Address(kAudioHardwarePropertyDefaultOutputDevice);
    Check(AudioObjectSetPropertyData(kAudioObjectSystemObject, &address, 0, nullptr, sizeof(device), &device));
}
static void JSON(id value) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:value options:NSJSONWritingSortedKeys error:nil];
    if (!data || fwrite(data.bytes, 1, data.length, stdout) != data.length) @throw @"OUTPUT_FAILED";
    fflush(stdout);
}
static void Restore(NSDictionary *record) {
    NSString *uid = record[@"route_uid"];
    if (![uid isKindOfClass:NSString.class] || ![uid hasPrefix:@"app.uchenik.output."]) @throw @"INVALID_ROUTE";
    AudioDeviceID route = ByUID(uid);
    if (!route) return;
    if (![StringProperty(route, kAudioObjectPropertyName) isEqual:@"Ученик: звук + динамики"]) @throw @"FOREIGN_ROUTE";
    // Пользователь мог сам выбрать другой выход во время урока: его новое решение не отменяем.
    if (DefaultOutput() == route) {
        AudioDeviceID previous = ByUID(record[@"previous_uid"]);
        if (!previous) @throw @"PREVIOUS_OUTPUT_DISCONNECTED";
        SetOutput(previous);
    }
    Check(AudioHardwareDestroyAggregateDevice(route));
}
static int Guard() {
    @autoreleasepool {
        char *line = nullptr;
        size_t size = 0;
        ssize_t length = getline(&line, &size, stdin);
        if (length <= 0 || length > 8192) { free(line); return 2; }
        NSData *data = [NSData dataWithBytes:line length:length];
        free(line);
        NSDictionary *record = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
        if (![record isKindOfClass:NSDictionary.class]) return 2;
        while (getchar() != EOF) {} // EOF и при SIGKILL аудиопроцесса; guard не захватывает звук.
        @try { Restore(record); return 0; }
        @catch (...) { fprintf(stderr, "OUTPUT_RESTORE_FAILED\n"); return 2; }
    }
}
static std::atomic<bool> stopped(false);
static void StopSignal(int) { stopped.store(true); }

static int Audio(NSString *executable) {
    AudioDeviceID blackhole = BlackHole();
    if (!blackhole) @throw @"BLACKHOLE_INSTALL_REQUIRED";
    AudioDeviceID previous = DefaultOutput();
    NSString *previousUID = StringProperty(previous, kAudioDevicePropertyDeviceUID);
    if (!previous || previous == blackhole || !previousUID.length || [previousUID hasPrefix:@"app.uchenik.output."]
        || Channels(previous, kAudioDevicePropertyScopeOutput) < 2) @throw @"SPEAKER_OUTPUT_REQUIRED";
    NSString *uid = [@"app.uchenik.output." stringByAppendingString:NSUUID.UUID.UUIDString];
    NSDictionary *record = @{@"route_uid":uid, @"previous_uid":previousUID};
    // Отдельный процесс владеет восстановлением. Запускается до изменения default output.
    NSTask *guard = [NSTask new];
    guard.executableURL = [NSURL fileURLWithPath:executable];
    guard.arguments = @[@"guard"];
    NSPipe *lease = [NSPipe pipe];
    guard.standardInput = lease;
    guard.standardOutput = [NSFileHandle fileHandleWithNullDevice];
    guard.standardError = [NSFileHandle fileHandleWithStandardError];
    NSError *error = nil;
    if (![guard launchAndReturnError:&error]) @throw @"RESTORE_GUARD_FAILED";
    NSData *state = [NSJSONSerialization dataWithJSONObject:record options:0 error:nil];
    [lease.fileHandleForWriting writeData:state];
    [lease.fileHandleForWriting writeData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]];
    AudioDeviceID aggregate = kAudioObjectUnknown;
    AVAudioEngine *engine = [AVAudioEngine new];
    bool tapped = false;
    int result = 0;
    std::mutex outputLock;
    @try {
        NSDictionary *description = @{
            @kAudioAggregateDeviceNameKey:@"Ученик: звук + динамики",
            @kAudioAggregateDeviceUIDKey:uid,
            @kAudioAggregateDeviceIsPrivateKey:@NO,
            @kAudioAggregateDeviceIsStackedKey:@YES,
            @kAudioAggregateDeviceMainSubDeviceKey:previousUID,
            @kAudioAggregateDeviceSubDeviceListKey:@[
                @{@kAudioSubDeviceUIDKey:previousUID},
                @{@kAudioSubDeviceUIDKey:@"BlackHole2ch_UID", @kAudioSubDeviceDriftCompensationKey:@YES}
            ]
        };
        Check(AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)description, &aggregate));
        // Вход выбирается по device ID, без изменения default input/личного микрофона.
        AVAudioInputNode *input = engine.inputNode;
        Check(AudioUnitSetProperty(input.audioUnit, kAudioOutputUnitProperty_CurrentDevice,
                                   kAudioUnitScope_Global, 0, &blackhole, sizeof(blackhole)));
        AVAudioFormat *source = [input outputFormatForBus:0];
        if (source.channelCount != 2 || source.sampleRate <= 0) @throw @"BLACKHOLE_FORMAT_INVALID";
        AVAudioFormat *target = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatFloat32
                                                              sampleRate:16000 channels:1 interleaved:NO];
        AVAudioConverter *converter = [[AVAudioConverter alloc] initFromFormat:source toFormat:target];
        if (!converter) @throw @"AUDIO_CONVERTER_FAILED";
        // Один выходной пакет соответствует непрерывным samples, не wall-clock callbacks.
        __block uint64_t samples = 0;
        __block bool bad = false;
        std::mutex *outputMutex = &outputLock;
        [input installTapOnBus:0 bufferSize:2048 format:source block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) {
            (void)when;
            std::lock_guard<std::mutex> lock(*outputMutex);
            if (bad) return;
            AVAudioFrameCount capacity = (AVAudioFrameCount)ceil(buffer.frameLength * 16000.0 / source.sampleRate) + 64;
            AVAudioPCMBuffer *converted = [[AVAudioPCMBuffer alloc] initWithPCMFormat:target frameCapacity:capacity];
            __block BOOL supplied = NO;
            NSError *conversionError = nil;
            AVAudioConverterOutputStatus status = [converter convertToBuffer:converted error:&conversionError
                withInputFromBlock:^AVAudioBuffer *(AVAudioPacketCount count, AVAudioConverterInputStatus *state) {
                    (void)count;
                    if (supplied) { *state = AVAudioConverterInputStatus_NoDataNow; return nil; }
                    supplied = YES; *state = AVAudioConverterInputStatus_HaveData; return buffer;
                }];
            if (status == AVAudioConverterOutputStatus_Error || conversionError) { bad = true; return; }
            if (!converted.frameLength) return;
            uint32_t bytes = converted.frameLength * sizeof(float);
            double pts = samples / 16000.0;
            if (fwrite(&bytes, 1, 4, stdout) != 4 || fwrite(&pts, 1, 8, stdout) != 8
                || fwrite(converted.floatChannelData[0], 1, bytes, stdout) != bytes || fflush(stdout)) { bad = true; return; }
            samples += converted.frameLength;
        }];
        tapped = true;
        signal(SIGTERM, StopSignal); signal(SIGINT, StopSignal); signal(SIGPIPE, SIG_IGN);
        // EOF/байт родителя останавливает запись даже при аварийном выходе Python.
        std::thread([] { getchar(); stopped.store(true); }).detach();
        fwrite("UCKPCM1\n", 1, 8, stdout); fflush(stdout);
        if (![engine startAndReturnError:&error]) @throw @"BLACKHOLE_INPUT_FAILED";
        SetOutput(aggregate);
        while (!stopped.load()) {
            [NSThread sleepForTimeInterval:0.05];
            std::lock_guard<std::mutex> lock(outputLock);
            if (bad || !guard.running || DefaultOutput() != aggregate || BlackHole() != blackhole) {
                result = 2; break;
            }
        }
        [engine stop];
        [input removeTapOnBus:0]; tapped = false;
        std::lock_guard<std::mutex> lock(outputLock);
        if (bad) result = 2;
    } @catch (...) { result = 2; }
    @finally {
        [engine stop];
        if (tapped) [engine.inputNode removeTapOnBus:0];
        [lease.fileHandleForWriting closeFile];
        [guard waitUntilExit];
        if (guard.terminationStatus != 0) result = 2;
    }
    return result;
}
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        @try {
            if (argc < 2) return 2;
            NSString *command = @(argv[1]);
            if ([command isEqual:@"guard"]) return Guard();
            if ([command isEqual:@"status"]) {
                NSOperatingSystemVersion os = NSProcessInfo.processInfo.operatingSystemVersion;
                NSMutableDictionary *state = [@{@"blackhole_installed":@(BlackHole() != 0), @"major":@(os.majorVersion),
                       @"backend":os.majorVersion < 13 ? @"blackhole-output" : @"screencapturekit-application"} mutableCopy];
                // UID нужен только локальной CI-пробе; в обычный отчёт его не выводим.
                if (argc == 3 && !strcmp(argv[2], "--route-details")) {
                    state[@"default_output_uid"] = StringProperty(DefaultOutput(), kAudioDevicePropertyDeviceUID);
                }
                JSON(state);
                return 0;
            }
            if ([command isEqual:@"audio"] && argc == 3 && !strcmp(argv[2], "--consent-computer-output")) {
                return Audio(NSBundle.mainBundle.executablePath ?: @(argv[0]));
            }
            return 2;
        } @catch (...) { fprintf(stderr, "MAC_AUDIO_FAILED\n"); return 2; }
    }
}
