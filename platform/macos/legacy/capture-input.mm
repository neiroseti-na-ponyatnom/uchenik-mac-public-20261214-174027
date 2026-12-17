// Входной AUHAL: не создаёт второй output writer в loopback-устройстве.
// Включается штатной командой audio; AVAudioEngine остаётся сравнительным режимом.
#include <deque>
#include <algorithm>

struct InputCapture {
    AudioUnit unit = nullptr;
    AVAudioFormat *format = nil;
    std::mutex mutex;
    std::deque<AVAudioPCMBuffer *> pending;
    uint64_t frames = 0, callbacks = 0;
    double lastCallback = 0, peak = 0;
    OSStatus error = noErr;
};

static OSStatus CaptureInput(void *opaque, AudioUnitRenderActionFlags *flags,
                            const AudioTimeStamp *timestamp, UInt32 bus, UInt32 frames,
                            AudioBufferList *unused) {
    (void)bus; (void)unused;
    InputCapture *state = static_cast<InputCapture *>(opaque);
    @autoreleasepool {
        AVAudioPCMBuffer *buffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:state->format frameCapacity:frames];
        if (!buffer) return kAudio_MemFullError;
        buffer.frameLength = frames;
        OSStatus status = AudioUnitRender(state->unit, flags, timestamp, 1, frames, buffer.mutableAudioBufferList);
        std::lock_guard<std::mutex> lock(state->mutex);
        if (status != noErr) { state->error = status; return status; }
        if (state->pending.size() >= 128) { state->error = kAudioUnitErr_TooManyFramesToProcess; return state->error; }
        ++state->callbacks; state->frames += frames;
        state->lastCallback = NSProcessInfo.processInfo.systemUptime;
        for (UInt32 c = 0; c < buffer.format.channelCount; ++c)
            for (UInt32 f = 0; f < frames; ++f)
                state->peak = std::max(state->peak, std::fabs((double)buffer.floatChannelData[c][f]));
        state->pending.push_back(buffer);
    }
    return noErr;
}

static int InputAudio(NSString *executable) {
    role = "audio";
    Stage(63, "check-microphone-permission");
    if ([AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio] != AVAuthorizationStatusAuthorized)
        return Diagnostic(63, "MICROPHONE_PERMISSION_REQUIRED: разреши аудиовход помощнику в настройках конфиденциальности");
    AudioDeviceID blackhole = BlackHole(), previous = DefaultOutput();
    NSString *previousUID = StringProperty(previous, kAudioDevicePropertyDeviceUID);
    if (!blackhole) return Diagnostic(30, "BLACKHOLE_INSTALL_REQUIRED: нужен официальный BlackHole 2ch");
    if (!previous || previous == blackhole || !previousUID.length || [previousUID hasPrefix:@"app.uchenik.output."]
        || Channels(previous, kAudioDevicePropertyScopeOutput) < 2)
        return Diagnostic(32, "SPEAKER_OUTPUT_REQUIRED: выбери обычный выход с двумя каналами");
    NSString *uid = [@"app.uchenik.output." stringByAppendingString:NSUUID.UUID.UUIDString];
    NSTask *guard = [NSTask new];
    guard.executableURL = [NSURL fileURLWithPath:executable]; guard.arguments = @[@"guard"];
    NSPipe *lease = [NSPipe pipe]; guard.standardInput = lease;
    guard.standardOutput = [NSFileHandle fileHandleWithNullDevice];
    guard.standardError = [NSFileHandle fileHandleWithStandardError];
    NSError *error = nil;
    Stage(34, "launch-restore-guard");
    if (![guard launchAndReturnError:&error]) return Diagnostic(34, "RESTORE_GUARD_FAILED", ErrorDetails(error));
    NSData *record = [NSJSONSerialization dataWithJSONObject:@{@"route_uid":uid, @"previous_uid":previousUID} options:0 error:nil];
    [lease.fileHandleForWriting writeData:record];
    [lease.fileHandleForWriting writeData:[@"\n" dataUsingEncoding:NSUTF8StringEncoding]];
    InputCapture state;
    AudioDeviceID aggregate = 0;
    bool initialized = false, running = false;
    int result = 0;
    uint64_t samples = 0;
    double convertedPeak = 0;
    @try {
        Stage(40, "create-aggregate-output");
        NSDictionary *description = @{
            @kAudioAggregateDeviceNameKey:@"Ученик: звук + динамики", @kAudioAggregateDeviceUIDKey:uid,
            @kAudioAggregateDeviceIsPrivateKey:@NO, @kAudioAggregateDeviceIsStackedKey:@YES,
            @kAudioAggregateDeviceMainSubDeviceKey:previousUID,
            @kAudioAggregateDeviceSubDeviceListKey:@[
                @{@kAudioSubDeviceUIDKey:previousUID},
                @{@kAudioSubDeviceUIDKey:@"BlackHole2ch_UID", @kAudioSubDeviceDriftCompensationKey:@YES} ]};
        Check(AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)description, &aggregate), "aggregate-create");
        SetOutput(aggregate);
        Stage(64, "create-input-only-auhal");
        AudioComponentDescription component = {kAudioUnitType_Output, kAudioUnitSubType_HALOutput,
                                               kAudioUnitManufacturer_Apple, 0, 0};
        AudioComponent found = AudioComponentFindNext(nullptr, &component);
        if (!found) @throw @"AUHAL_UNAVAILABLE";
        Check(AudioComponentInstanceNew(found, &state.unit), "auhal-create");
        UInt32 on = 1, off = 0;
        Check(AudioUnitSetProperty(state.unit, kAudioOutputUnitProperty_EnableIO, kAudioUnitScope_Input, 1, &on, sizeof(on)), "enable-input");
        Check(AudioUnitSetProperty(state.unit, kAudioOutputUnitProperty_EnableIO, kAudioUnitScope_Output, 0, &off, sizeof(off)), "disable-output");
        Check(AudioUnitSetProperty(state.unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &blackhole, sizeof(blackhole)), "input-device-set");
        AudioStreamBasicDescription hardware = {};
        UInt32 bytes = sizeof(hardware);
        Check(AudioUnitGetProperty(state.unit, kAudioUnitProperty_StreamFormat, kAudioUnitScope_Input, 1, &hardware, &bytes), "read-hardware-format");
        if (hardware.mSampleRate <= 0 || hardware.mChannelsPerFrame != 2) @throw @"BLACKHOLE_FORMAT_INVALID";
        state.format = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatFloat32
            sampleRate:hardware.mSampleRate channels:2 interleaved:NO];
        const AudioStreamBasicDescription *client = state.format.streamDescription;
        Check(AudioUnitSetProperty(state.unit, kAudioUnitProperty_StreamFormat, kAudioUnitScope_Output, 1, client, sizeof(*client)), "set-client-input-format");
        AURenderCallbackStruct callback = {CaptureInput, &state};
        Check(AudioUnitSetProperty(state.unit, kAudioOutputUnitProperty_SetInputCallback, kAudioUnitScope_Global, 0, &callback, sizeof(callback)), "input-callback");
        Check(AudioUnitInitialize(state.unit), "initialize-input"); initialized = true;
        AVAudioFormat *target = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatFloat32 sampleRate:16000 channels:1 interleaved:NO];
        AVAudioConverter *converter = [[AVAudioConverter alloc] initFromFormat:state.format toFormat:target];
        if (!converter) @throw @"AUDIO_CONVERTER_FAILED";
        Diagnostic(0, "INPUT_ONLY_TOPOLOGY: только чтение BlackHole; выход AUHAL отключён",
            @{@"hardware_rate":@(hardware.mSampleRate), @"client_rate":@(state.format.sampleRate),
              @"source_channels":@2, @"output_enabled":@NO, @"clock_source_uid":previousUID});
        signal(SIGTERM, StopSignal); signal(SIGINT, StopSignal); signal(SIGPIPE, SIG_IGN); signal(SIGUSR1, RoutingSignal);
        std::thread([] { getchar(); stopped.store(true); }).detach();
        fwrite("UCKPCM1\n", 1, 8, stdout); fflush(stdout);
        Stage(46, "start-input-only-auhal");
        Check(AudioOutputUnitStart(state.unit), "start-input"); running = true;
        AudioDeviceID actual = 0; bytes = sizeof(actual);
        OSStatus readback = AudioUnitGetProperty(state.unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &actual, &bytes);
        Diagnostic(0, "INPUT_DEVICE_OBSERVATION: фактическое устройство AudioUnit",
            @{@"readback_osstatus":@(readback), @"actual_id":@(actual), @"expected_id":@(blackhole),
              @"actual_uid":StringProperty(actual, kAudioDevicePropertyDeviceUID), @"expected_uid":@"BlackHole2ch_UID"}, "after-engine-start");
        double lastObservation = 0;
        while (!stopped.load()) {
            AVAudioPCMBuffer *buffer = nil;
            uint64_t callbacks; double age;
            {
                std::lock_guard<std::mutex> lock(state.mutex);
                if (state.error != noErr) Check(state.error, "input-render");
                if (!state.pending.empty()) { buffer = state.pending.front(); state.pending.pop_front(); }
                callbacks = state.callbacks; age = NSProcessInfo.processInfo.systemUptime - state.lastCallback;
            }
            if (buffer) {
                AVAudioFrameCount capacity = (AVAudioFrameCount)ceil(buffer.frameLength * 16000. / state.format.sampleRate) + 64;
                AVAudioPCMBuffer *converted = [[AVAudioPCMBuffer alloc] initWithPCMFormat:target frameCapacity:capacity];
                __block BOOL supplied = NO;
                NSError *conversionError = nil;
                AVAudioConverterOutputStatus status = [converter convertToBuffer:converted error:&conversionError
                    withInputFromBlock:^AVAudioBuffer *(AVAudioPacketCount requested, AVAudioConverterInputStatus *inputStatus) {
                        (void)requested;
                        if (supplied) { *inputStatus = AVAudioConverterInputStatus_NoDataNow; return nil; }
                        supplied = YES; *inputStatus = AVAudioConverterInputStatus_HaveData; return buffer;
                    }];
                if (status == AVAudioConverterOutputStatus_Error || conversionError) @throw @"PCM_CONVERSION_FAILED";
                if (converted.frameLength) {
                    uint32_t length = converted.frameLength * sizeof(float); double pts = samples / 16000.;
                    for (UInt32 i = 0; i < converted.frameLength; ++i) convertedPeak = std::max(convertedPeak, std::fabs((double)converted.floatChannelData[0][i]));
                    if (fwrite(&length, 1, 4, stdout) != 4 || fwrite(&pts, 1, 8, stdout) != 8
                        || fwrite(converted.floatChannelData[0], 1, length, stdout) != length || fflush(stdout)) @throw @"PCM_STDOUT_FAILED";
                    samples += converted.frameLength;
                }
            } else [NSThread sleepForTimeInterval:.005];
            bool requested = wavCheckpoint != 0;
            double now = NSProcessInfo.processInfo.systemUptime;
            if (requested || now - lastObservation >= 1) {
                wavCheckpoint = 0; lastObservation = now;
                UInt32 enabled = 1; bytes = sizeof(enabled);
                OSStatus enabledStatus = AudioUnitGetProperty(state.unit, kAudioOutputUnitProperty_EnableIO,
                    kAudioUnitScope_Output, 0, &enabled, &bytes);
                Diagnostic(0, "LIVE_ROUTING: входной AUHAL во время записи",
                    @{@"trigger":requested ? @"wav-checkpoint" : @"periodic", @"engine_running":@(running),
                      @"input_unit":UnitEvidence(state.unit), @"output_unit":@{@"enabled":@(enabled), @"readback_osstatus":@(enabledStatus)},
                      @"capture_topology":@"input-only-auhal", @"system_output":DeviceEvidence(DefaultOutput()),
                      @"expected_route":DeviceEvidence(aggregate), @"expected_capture":DeviceEvidence(blackhole),
                      @"tap_callbacks":@(callbacks), @"last_callback_age_seconds":@(age),
                      @"tap_rate":@(state.format.sampleRate), @"tap_channels":@2}, "live-routing");
                if (!guard.running) @throw @"RESTORE_GUARD_EXITED";
                if (DefaultOutput() != aggregate) @throw @"OUTPUT_ROUTE_CHANGED";
                if (BlackHole() != blackhole) @throw @"BLACKHOLE_CHANGED";
                if (callbacks && age > 2) @throw @"INPUT_CALLBACKS_STOPPED";
            }
        }
    } @catch (id exception) { result = ExceptionDiagnostic(exception); }
      @catch (...) { result = Diagnostic(62, "INPUT_CAPTURE_FAILED"); }
    @finally {
        if (running) AudioOutputUnitStop(state.unit);
        if (initialized) AudioUnitUninitialize(state.unit);
        if (state.unit) AudioComponentInstanceDispose(state.unit);
        Diagnostic(0, "PCM_LEVELS: входной AUHAL и преобразование",
            @{@"tap_callbacks":@(state.callbacks), @"tap_frames":@(state.frames), @"raw_peak":@(state.peak),
              @"converted_peak":@(convertedPeak), @"output_enabled":@NO}, "capture-summary");
        [lease.fileHandleForWriting closeFile]; [guard waitUntilExit];
        if (guard.terminationStatus != 0) result = Diagnostic(57, "OUTPUT_RESTORE_FAILED");
    }
    return Diagnostic(result, result == 0 ? "AUDIO_STOPPED" : "AUDIO_EXIT", nil, "audio-exit");
}
