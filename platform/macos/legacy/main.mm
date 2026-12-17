// macOS 12: системный CoreAudio/AVAudioEngine; код BlackHole не включается.
#import <Foundation/Foundation.h>
#import <AVFAudio/AVFAudio.h>
#import <AVFoundation/AVFoundation.h>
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
#include <memory>
#include <thread>
#include <unistd.h>
#include <cerrno>
#include <vector>

// Диагностика отказов; PCM stdout и восстановление маршрута сохраняются.
static const char *role = "main";
static thread_local const char *phase = "dispatch";
static thread_local int phaseCode = 12;
static void Stage(int code, const char *name) { phaseCode = code; phase = name; }
static int Diagnostic(int code, const char *reason, NSDictionary *details = nil,
                      const char *at = nullptr) {
    @try {
        NSMutableDictionary *row = [@{@"role":@(role), @"pid":@(getpid()), @"code":@(code),
            @"stage":@(at ? at : phase), @"reason":@(reason)} mutableCopy];
        if (details) row[@"details"] = details;
        NSData *data = [NSJSONSerialization dataWithJSONObject:row options:0 error:nil];
        if (data) { fwrite(data.bytes, 1, data.length, stderr); fputc('\n', stderr); }
        else fprintf(stderr, "UCHENIK_DIAG code=%d reason=%s\n", code, reason);
        fflush(stderr);
    } @catch (...) {
        fprintf(stderr, "UCHENIK_DIAG role=%s code=%d stage=%s reason=%s\n", role, code, at ? at : phase, reason);
        fflush(stderr);
    }
    return code;
}
static NSDictionary *ErrorDetails(NSError *error) {
    return error ? @{@"domain":error.domain ?: @"", @"error_code":@(error.code)} : @{};
}
static int ExceptionDiagnostic(id exception) {
    NSDictionary *details = @{@"exception_type":@"unknown"};
    if ([exception isKindOfClass:NSException.class]) {
        NSException *e = exception;
        details = @{@"exception_type":@"NSException", @"name":e.name ?: @"", @"message":e.reason ?: @""};
    } else if ([exception isKindOfClass:NSString.class]) {
        details = @{@"exception_type":@"NSString", @"message":exception};
    }
    return Diagnostic(phaseCode, "EXCEPTION: ошибка на указанном этапе", details);
}

static void Check(OSStatus status, const char *operation) {
    if (status != noErr) {
        Diagnostic(phaseCode, "COREAUDIO_FAILED: системная аудиооперация завершилась с ошибкой", @{@"osstatus":@(status), @"operation":@(operation)});
        @throw [NSException exceptionWithName:@"CoreAudio" reason:@"COREAUDIO_FAILED" userInfo:nil];
    }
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
    Check(AudioObjectGetPropertyDataSize(kAudioObjectSystemObject, &address, 0, nullptr, &bytes), "devices-size");
    std::vector<AudioDeviceID> result(bytes / sizeof(AudioDeviceID));
    Check(AudioObjectGetPropertyData(kAudioObjectSystemObject, &address, 0, nullptr, &bytes, result.data()), "devices-read");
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
    Check(AudioObjectGetPropertyData(kAudioObjectSystemObject, &address, 0, nullptr, &bytes, &device), "default-output-read");
    return device;
}
static void SetOutput(AudioDeviceID device) {
    auto address = Address(kAudioHardwarePropertyDefaultOutputDevice);
    Check(AudioObjectSetPropertyData(kAudioObjectSystemObject, &address, 0, nullptr, sizeof(device), &device), "default-output-set");
}
static void JSON(id value) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:value options:NSJSONWritingSortedKeys error:nil];
    if (!data || fwrite(data.bytes, 1, data.length, stdout) != data.length) @throw @"OUTPUT_FAILED";
    fflush(stdout);
}
static void Restore(NSDictionary *record) {
    Stage(70, "restore-validate-route-uid");
    NSString *uid = record[@"route_uid"];
    if (![uid isKindOfClass:NSString.class] || ![uid hasPrefix:@"app.uchenik.output."]) @throw @"INVALID_ROUTE";
    Stage(71, "restore-find-route");
    AudioDeviceID route = ByUID(uid);
    if (!route) return;
    Stage(72, "restore-validate-route-owner");
    if (![StringProperty(route, kAudioObjectPropertyName) isEqual:@"Ученик: звук + динамики"]) @throw @"FOREIGN_ROUTE";
    // Пользователь мог сам выбрать другой выход во время урока: его новое решение не отменяем.
    Stage(73, "restore-read-current-output");
    if (DefaultOutput() == route) {
        Stage(74, "restore-find-previous-output");
        AudioDeviceID previous = ByUID(record[@"previous_uid"]);
        if (!previous) @throw @"PREVIOUS_OUTPUT_DISCONNECTED";
        Stage(75, "restore-select-previous-output");
        SetOutput(previous);
    }
    Stage(76, "restore-destroy-aggregate");
    Check(AudioHardwareDestroyAggregateDevice(route), "aggregate-destroy");
}
static int Guard() {
    role = "guard";
    @autoreleasepool {
        Stage(20, "guard-read-record");
        char *line = nullptr;
        size_t size = 0;
        ssize_t length = getline(&line, &size, stdin);
        if (length <= 0 || length > 8192) { free(line); return Diagnostic(20, "GUARD_RECORD_LENGTH: нет допустимой записи восстановления"); }
        NSData *data = [NSData dataWithBytes:line length:length];
        free(line);
        Stage(21, "guard-parse-record");
        NSDictionary *record = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
        if (![record isKindOfClass:NSDictionary.class]) return Diagnostic(21, "GUARD_RECORD_JSON: запись восстановления не является объектом JSON");
        while (getchar() != EOF) {} // EOF и при SIGKILL аудиопроцесса; guard не захватывает звук.
        Stage(22, "guard-restore");
        @try { Restore(record); return Diagnostic(0, "GUARD_RESTORED: выход восстановлен или уже выбран пользователем"); }
        @catch (id exception) { return ExceptionDiagnostic(exception); }
        @catch (...) { return Diagnostic(23, "GUARD_UNKNOWN_EXCEPTION: неизвестное исключение восстановления"); }
    }
}
static std::atomic<bool> stopped(false);
static void StopSignal(int) { stopped.store(true); }
static volatile sig_atomic_t wavCheckpoint = 0;
static void RoutingSignal(int) { wavCheckpoint = 1; }

// Readback не выбирает устройство и не влияет на успешность захвата.
static void ObserveInput(AVAudioInputNode *input, AudioDeviceID expected, const char *at) {
    @try {
        AudioDeviceID actual = kAudioObjectUnknown;
        UInt32 bytes = sizeof(actual);
        OSStatus status = AudioUnitGetProperty(input.audioUnit, kAudioOutputUnitProperty_CurrentDevice,
                                               kAudioUnitScope_Global, 0, &actual, &bytes);
        Diagnostic(0, "INPUT_DEVICE_OBSERVATION: фактическое устройство AudioUnit",
            @{@"readback_osstatus":@(status), @"expected_id":@(expected), @"actual_id":@(actual),
              @"expected_uid":StringProperty(expected, kAudioDevicePropertyDeviceUID),
              @"actual_uid":status == noErr ? StringProperty(actual, kAudioDevicePropertyDeviceUID) : @""}, at);
    } @catch (...) { Diagnostic(0, "INPUT_OBSERVATION_UNAVAILABLE: диагностическое чтение недоступно", nil, at); }
}

// Полный readback выполняется в управляющем потоке, не в real-time callback.
static NSDictionary *DeviceEvidence(AudioDeviceID device) {
    auto address = Address(kAudioAggregateDevicePropertyFullSubDeviceList);
    CFArrayRef subdevices = nullptr;
    UInt32 bytes = sizeof(subdevices);
    OSStatus status = AudioObjectGetPropertyData(device, &address, 0, nullptr, &bytes, &subdevices);
    NSArray *uids = status == noErr && subdevices ? CFBridgingRelease(subdevices) : @[];
    return @{@"id":@(device), @"uid":StringProperty(device, kAudioDevicePropertyDeviceUID),
        @"input_channels":@(Channels(device, kAudioDevicePropertyScopeInput)),
        @"output_channels":@(Channels(device, kAudioDevicePropertyScopeOutput)), @"subdevice_uids":uids};
}
static NSDictionary *UnitEvidence(AudioUnit unit) {
    AudioDeviceID device = kAudioObjectUnknown;
    UInt32 bytes = sizeof(device);
    OSStatus status = AudioUnitGetProperty(unit, kAudioOutputUnitProperty_CurrentDevice,
        kAudioUnitScope_Global, 0, &device, &bytes);
    return @{@"readback_osstatus":@(status), @"device":DeviceEvidence(device)};
}
static void ObserveRouting(AVAudioEngine *engine, AudioDeviceID route, AudioDeviceID blackhole,
                           uint64_t callbacks, double lastCallbackAge, unsigned changes, bool wav) {
    AVAudioFormat *tap = [engine.inputNode outputFormatForBus:0];
    Diagnostic(0, "LIVE_ROUTING: вход tap и выход во время работающего помощника",
        @{@"trigger":wav ? @"wav-checkpoint" : @"periodic", @"uptime":@(NSProcessInfo.processInfo.systemUptime),
          @"engine_running":@(engine.running), @"input_unit":UnitEvidence(engine.inputNode.audioUnit),
          @"output_unit":UnitEvidence(engine.outputNode.audioUnit), @"system_output":DeviceEvidence(DefaultOutput()),
          @"expected_route":DeviceEvidence(route), @"expected_capture":DeviceEvidence(blackhole),
          @"tap_channels":@(tap.channelCount), @"tap_rate":@(tap.sampleRate),
          @"tap_callbacks":@(callbacks), @"last_callback_age_seconds":@(lastCallbackAge),
          @"configuration_changes":@(changes)}, "live-routing");
}

static int Audio(NSString *executable, bool observeRouting = false) {
    role = "audio";
    // Проверяем эффективное разрешение процесса, а не только строку в TCC.db.
    // Не вызываем диалог автоматически и не включаем личный микрофон.
    Stage(63, "check-microphone-permission");
    AVAuthorizationStatus permission = [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
    NSString *permissionName = permission == AVAuthorizationStatusAuthorized ? @"authorized" :
        permission == AVAuthorizationStatusDenied ? @"denied" :
        permission == AVAuthorizationStatusRestricted ? @"restricted" : @"not-determined";
    NSDictionary *permissionDetails = @{@"authorization_status":@(permission), @"authorization":permissionName,
        @"executable":executable, @"bundle_id":NSBundle.mainBundle.bundleIdentifier ?: @""};
    if (permission != AVAuthorizationStatusAuthorized)
        return Diagnostic(63, "MICROPHONE_PERMISSION_REQUIRED: macOS не разрешила аудиовход помощнику. Разреши доступ в настройках конфиденциальности и повтори запуск", permissionDetails);
    Diagnostic(0, "MICROPHONE_PERMISSION: macOS разрешила аудиовход помощнику", permissionDetails);
    Stage(30, "find-blackhole");
    AudioDeviceID blackhole = BlackHole();
    if (!blackhole) @throw @"BLACKHOLE_INSTALL_REQUIRED";
    Stage(31, "read-default-output");
    AudioDeviceID previous = DefaultOutput();
    Stage(32, "validate-speaker-output");
    NSString *previousUID = StringProperty(previous, kAudioDevicePropertyDeviceUID);
    if (!previous || previous == blackhole || !previousUID.length || [previousUID hasPrefix:@"app.uchenik.output."]
        || Channels(previous, kAudioDevicePropertyScopeOutput) < 2) @throw @"SPEAKER_OUTPUT_REQUIRED";
    Stage(33, "prepare-restore-guard");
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
    Stage(34, "launch-restore-guard");
    if (![guard launchAndReturnError:&error]) {
        Diagnostic(34, "RESTORE_GUARD_FAILED: не запущен процесс восстановления", ErrorDetails(error));
        @throw @"RESTORE_GUARD_FAILED";
    }
    Stage(35, "write-restore-record");
    NSData *state = [NSJSONSerialization dataWithJSONObject:record options:0 error:nil];
    [lease.fileHandleForWriting writeData:state];
    [lease.fileHandleForWriting writeData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]];
    AudioDeviceID aggregate = kAudioObjectUnknown;
    AVAudioEngine *engine = nil;
    id configurationObserver = nil;
    auto changeCounter = std::make_shared<std::atomic<unsigned>>(0);
    bool tapped = false;
    int result = 0;
    std::mutex outputLock;
    __block uint64_t tapFrames = 0, tapCallbacks = 0;
    __block double rawPeak0 = 0, rawPeak1 = 0, convertedPeak = 0;
    __block bool rawFloatObserved = false;
    __block double lastCallback = NSProcessInfo.processInfo.systemUptime;
    @try {
        Stage(37, "describe-aggregate-output");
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
        Stage(40, "create-aggregate-output");
        Check(AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)description, &aggregate), "aggregate-create");
        // Сначала фиксируем системный маршрут WAV, затем создаём движок.
        // Его собственные вход/выход работают на одном BlackHole: иначе AVAudioEngine
        // может собрать CADefaultDeviceAggregate и перезапустить или остановить tap.
        if (!observeRouting) SetOutput(aggregate);
        Stage(36, "create-audio-engine");
        engine = [AVAudioEngine new];
        configurationObserver = [NSNotificationCenter.defaultCenter
            addObserverForName:AVAudioEngineConfigurationChangeNotification object:engine queue:nil
            usingBlock:^(NSNotification *notification) { (void)notification; changeCounter->fetch_add(1); }];
        Diagnostic(0, "ROUTING_MODE: режим привязки аудиодвижка",
            @{@"mode":observeRouting ? @"observe-original" : @"pinned-blackhole-io"});
        if (!observeRouting) {
            Stage(64, "set-engine-output-device");
            Check(AudioUnitSetProperty(engine.outputNode.audioUnit, kAudioOutputUnitProperty_CurrentDevice,
                kAudioUnitScope_Global, 0, &blackhole, sizeof(blackhole)), "engine-output-device-set");
        }
        // Вход выбирается по device ID, без изменения default input/личного микрофона.
        Stage(41, "obtain-engine-input-node");
        AVAudioInputNode *input = engine.inputNode;
        Stage(42, "set-blackhole-input-device");
        Check(AudioUnitSetProperty(input.audioUnit, kAudioOutputUnitProperty_CurrentDevice,
                                   kAudioUnitScope_Global, 0, &blackhole, sizeof(blackhole)), "input-device-set");
        ObserveInput(input, blackhole, "after-device-selection");
        Stage(43, "read-blackhole-format");
        // После прямого выбора AudioUnit outputFormat может оставаться от прежнего
        // устройства. У input node нет аппаратного преобразования: tap и converter
        // должны использовать текущий аппаратный формат входного scope.
        AVAudioFormat *source = [input inputFormatForBus:0];
        AVAudioFormat *nodeOutput = [input outputFormatForBus:0];
        Diagnostic(0, "INPUT_FORMAT: аппаратный вход, выход узла и целевой PCM",
            @{@"source_channels":@(source.channelCount), @"source_rate":@(source.sampleRate),
              @"node_output_channels":@(nodeOutput.channelCount), @"node_output_rate":@(nodeOutput.sampleRate),
              @"target_channels":@1, @"target_rate":@16000});
        if (source.channelCount != 2 || source.sampleRate <= 0) @throw @"BLACKHOLE_FORMAT_INVALID";
        Stage(44, "create-audio-converter");
        AVAudioFormat *target = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatFloat32
                                                              sampleRate:16000 channels:1 interleaved:NO];
        AVAudioConverter *converter = [[AVAudioConverter alloc] initFromFormat:source toFormat:target];
        if (!converter) @throw @"AUDIO_CONVERTER_FAILED";
        // Один выходной пакет соответствует непрерывным samples, не wall-clock callbacks.
        __block uint64_t samples = 0;
        __block bool bad = false;
        __block int badCode = 0;
        std::mutex *outputMutex = &outputLock;
        Stage(45, "install-input-tap");
        [input installTapOnBus:0 bufferSize:2048 format:source block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) {
            (void)when;
            std::lock_guard<std::mutex> lock(*outputMutex);
            if (bad) return;
            ++tapCallbacks; tapFrames += buffer.frameLength;
            lastCallback = NSProcessInfo.processInfo.systemUptime;
            // Только числовой замер: содержание звука в журнал не попадает.
            if (buffer.format.commonFormat == AVAudioPCMFormatFloat32 && buffer.floatChannelData) {
                rawFloatObserved = true;
                for (AVAudioFrameCount f = 0; f < buffer.frameLength; ++f) {
                    for (AVAudioChannelCount c = 0; c < buffer.format.channelCount && c < 2; ++c) {
                        float v = buffer.format.interleaved ? buffer.floatChannelData[0][f * buffer.format.channelCount + c]
                                                           : buffer.floatChannelData[c][f];
                        double peak = std::fabs((double)v);
                        if (c == 0 && peak > rawPeak0) rawPeak0 = peak;
                        if (c == 1 && peak > rawPeak1) rawPeak1 = peak;
                    }
                }
            }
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
            if (status == AVAudioConverterOutputStatus_Error || conversionError) {
                badCode = Diagnostic(60, "PCM_CONVERSION_FAILED: ошибка преобразования входного PCM", ErrorDetails(conversionError), "callback-convert");
                bad = true; return;
            }
            if (!converted.frameLength) return;
            for (AVAudioFrameCount f = 0; f < converted.frameLength; ++f) {
                double peak = std::fabs((double)converted.floatChannelData[0][f]);
                if (peak > convertedPeak) convertedPeak = peak;
            }
            uint32_t bytes = converted.frameLength * sizeof(float);
            double pts = samples / 16000.0;
            if (fwrite(&bytes, 1, 4, stdout) != 4 || fwrite(&pts, 1, 8, stdout) != 8
                || fwrite(converted.floatChannelData[0], 1, bytes, stdout) != bytes || fflush(stdout)) {
                int savedErrno = errno;
                badCode = Diagnostic(61, "PCM_STDOUT_FAILED: не записан пакет PCM", @{@"errno":@(savedErrno)}, "callback-write");
                bad = true; return;
            }
            samples += converted.frameLength;
        }];
        tapped = true;
        signal(SIGTERM, StopSignal); signal(SIGINT, StopSignal); signal(SIGPIPE, SIG_IGN);
        signal(SIGUSR1, RoutingSignal);
        // EOF/байт родителя останавливает запись даже при аварийном выходе Python.
        std::thread([] { getchar(); stopped.store(true); }).detach();
        fwrite("UCKPCM1\n", 1, 8, stdout); fflush(stdout);
        Stage(46, "start-audio-engine");
        if (![engine startAndReturnError:&error]) {
            Diagnostic(46, "BLACKHOLE_INPUT_FAILED: AVAudioEngine не запустил вход", ErrorDetails(error));
            @throw @"BLACKHOLE_INPUT_FAILED";
        }
        ObserveInput(input, blackhole, "after-engine-start");
        Stage(47, "select-aggregate-output");
        if (observeRouting) SetOutput(aggregate);
        ObserveInput(input, blackhole, "after-output-selection");
        double lastObservation = 0;
        while (!stopped.load()) {
            [NSThread sleepForTimeInterval:0.05];
            double now = NSProcessInfo.processInfo.systemUptime;
            uint64_t observedCallbacks;
            double callbackAge;
            {
                std::lock_guard<std::mutex> lock(outputLock);
                if (bad) { result = badCode; break; }
                observedCallbacks = tapCallbacks; callbackAge = now - lastCallback;
            }
            bool requested = wavCheckpoint != 0;
            if (requested) wavCheckpoint = 0;
            if (requested || now - lastObservation >= 1.0) {
                ObserveRouting(engine, aggregate, blackhole, observedCallbacks, callbackAge,
                    changeCounter->load(), requested);
                lastObservation = now;
            }
            // Сохранён прежний порядок и короткое замыкание четырёх проверок.
            Stage(48, "check-restore-guard");
            if (!guard.running) { result = Diagnostic(48, "RESTORE_GUARD_EXITED: процесс восстановления завершился во время захвата"); break; }
            Stage(49, "check-default-output");
            if (DefaultOutput() != aggregate) { result = Diagnostic(49, "OUTPUT_ROUTE_CHANGED: системный выход больше не является нашим маршрутом"); break; }
            Stage(50, "check-blackhole-present");
            if (BlackHole() != blackhole) { result = Diagnostic(50, "BLACKHOLE_CHANGED: устройство исчезло или изменилось"); break; }
        }
        Stage(51, "stop-audio-engine");
        ObserveInput(input, blackhole, "before-engine-stop");
        [engine stop];
        Stage(52, "remove-input-tap");
        [input removeTapOnBus:0]; tapped = false;
        std::lock_guard<std::mutex> lock(outputLock);
        if (bad) result = badCode;
    } @catch (id exception) { result = ExceptionDiagnostic(exception); }
      @catch (...) { result = Diagnostic(62, "AUDIO_UNKNOWN_EXCEPTION: неизвестное исключение аудиозахвата"); }
    @finally {
        ObserveInput(engine.inputNode, blackhole, "before-cleanup-stop");
        if (configurationObserver) [NSNotificationCenter.defaultCenter removeObserver:configurationObserver];
        Stage(53, "cleanup-stop-engine");
        [engine stop];
        Stage(54, "cleanup-remove-tap");
        if (tapped) [engine.inputNode removeTapOnBus:0];
        {
            std::lock_guard<std::mutex> lock(outputLock);
            Diagnostic(0, "PCM_LEVELS: замер tap до и после преобразования",
                @{@"tap_callbacks":@(tapCallbacks), @"tap_frames":@(tapFrames),
                  @"raw_float_observed":@(rawFloatObserved), @"raw_peak_channels":@[@(rawPeak0), @(rawPeak1)],
                  @"converted_peak":@(convertedPeak)}, "capture-summary");
        }
        Stage(55, "cleanup-close-guard-lease");
        [lease.fileHandleForWriting closeFile];
        Stage(56, "cleanup-wait-guard");
        [guard waitUntilExit];
        if (guard.terminationStatus != 0) result = Diagnostic(57, "OUTPUT_RESTORE_FAILED: процесс восстановления вернул ошибку",
            @{@"guard_returncode":@(guard.terminationStatus), @"prior_audio_code":@(result)});
    }
    return Diagnostic(result, result == 0 ? "AUDIO_STOPPED: штатная остановка аудиопомощника" : "AUDIO_EXIT: завершение с ранее указанной ошибкой", nil, "audio-exit");
}
#include "capture-input.mm"

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        @try {
            if (argc < 2) return Diagnostic(10, "COMMAND_MISSING: не указана команда помощника");
            NSString *command = @(argv[1]);
            if ([command isEqual:@"guard"]) return Guard();
            if ([command isEqual:@"status"]) {
                role = "status";
                Stage(13, "status-blackhole");
                NSOperatingSystemVersion os = NSProcessInfo.processInfo.operatingSystemVersion;
                NSMutableDictionary *state = [@{@"blackhole_installed":@(BlackHole() != 0), @"major":@(os.majorVersion),
                       @"backend":os.majorVersion < 13 ? @"blackhole-output" : @"screencapturekit-application"} mutableCopy];
                // UID нужен только локальной CI-пробе; в обычный отчёт его не выводим.
                if (argc == 3 && !strcmp(argv[2], "--route-details")) {
                    Stage(14, "status-default-output");
                    state[@"default_output_uid"] = StringProperty(DefaultOutput(), kAudioDevicePropertyDeviceUID);
                }
                Stage(15, "status-json-output");
                JSON(state);
                return Diagnostic(0, "STATUS_OK: состояние помощника записано");
            }
            if ([command isEqual:@"audio"] && (argc == 3 || (argc == 4 && !strcmp(argv[3], "--observe-routing")))
                && !strcmp(argv[2], "--consent-computer-output")) {
                NSString *executable = NSBundle.mainBundle.executablePath ?: @(argv[0]);
                return argc == 4 ? Audio(executable, true) : InputAudio(executable);
            }
            return Diagnostic(11, "COMMAND_INVALID: неизвестная команда или отсутствует согласие на звук");
        } @catch (id exception) { return ExceptionDiagnostic(exception); }
          @catch (...) { return Diagnostic(16, "MAC_AUDIO_FAILED: неизвестное исключение верхнего уровня"); }
    }
}
