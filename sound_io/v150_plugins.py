"""Plugin parameter layouts verified on recovered WoT v150 fixtures.
Field order from public Wwise RE reference (wwiser wparser_plg.py);
unknown semantics deliberately not invented. Independent read/write schemas.
"""
try:
    from .v150_extended import Codec
except ImportError:
    from v150_extended import Codec

def f(c,names,p=''):
    for n in names.split(): c.f32(p+n)
def u(c,names,p=''):
    for n in names.split(): c.u32(p+n)
def b(c,names,p=''):
    for n in names.split(): c.u8(p+n)
def bands(c,n,p):
    for i in range(n):
        q=f'{p}[{i}].'; u(c,'filter_type',q); f(c,'gain frequency q',q); b(c,'enabled',q)
def eq(c):
    bands(c,3,'band'); f(c,'output_level'); b(c,'process_lfe')
def sine(c):
    f(c,'frequency gain duration'); u(c,'channel_mask')
def silence(c): f(c,'duration random_minus random_plus')
def delay(c):
    f(c,'delay_time feedback wet_dry_mix output_level'); b(c,'feedback_enabled process_lfe')
def fdn(c):
    f(c,'reverb_time hf_ratio'); n=c.u32('number_of_delays'); f(c,'dry_level wet_level pre_delay'); b(c,'process_lfe'); mode=c.u32('delay_lengths_mode')
    if mode==1:
        if n>100000: raise ValueError('too many delay lines')
        for i in range(n): c.f32(f'delay[{i}]')
def room(c):
    f(c,'decay_time hf_damping diffusion stereo_width filter1_gain filter1_freq filter1_q filter2_gain filter2_freq filter2_q filter3_gain filter3_freq filter3_q front_level rear_level center_level lfe_level dry_level er_level reverb_level')
    b(c,'enable_early_reflections');u(c,'er_pattern'); f(c,'reverb_delay room_size er_front_back_delay density room_shape');u(c,'num_reverb_units');b(c,'enable_tone_controls');u(c,'filter1_pos filter1_curve filter2_pos filter2_curve filter3_pos filter3_curve');f(c,'input_center_level input_lfe_level density_delay_min density_delay_max density_delay_random_pct room_shape_min room_shape_max diffusion_delay_scale_pct diffusion_delay_max diffusion_delay_random_pct dc_filter_cut_freq reverb_unit_input_delay reverb_unit_input_delay_random_pct')
def flanger(c):
    f(c,'delay_time dry_level feedforward_level feedback_level mod_depth frequency');u(c,'waveform');f(c,'smooth pwm phase_offset');u(c,'phase_mode');f(c,'phase_spread output_level wet_dry_mix');b(c,'enable_lfo process_center process_lfe')
def distortion(c):
    bands(c,3,'pre_eq');bands(c,3,'post_eq');u(c,'distortion_type');f(c,'drive tone rectification output_level wet_dry_mix')
def convolution(c):
    f(c,'pre_delay front_rear_delay stereo_width input_center_level input_lfe_level input_stereo_width front_level rear_level center_level lfe_level dry_level wet_level');u(c,'algorithm_type');c.raw('uninterpreted_f32',4);c.raw('uninterpreted_flag',1)
def meter(c):
    f(c,'attack release minimum maximum hold');b(c,'infinite_hold mode scope apply_downstream_volume');u(c,'game_parameter_id')
def stereo_delay(c):
    for i in range(2):
        p=f'channel[{i}].';u(c,'input_type',p);f(c,'delay_time feedback crossfeed',p)
    u(c,'filter_type');f(c,'filter_gain filter_frequency filter_q dry_level wet_level front_rear_balance');b(c,'enable_feedback enable_crossfeed')
def gain(c): f(c,'fullband_gain lfe_gain')
def harmonizer(c):
    for i in range(2):
        p=f'voice[{i}].';b(c,'enable',p);f(c,'pitch_factor gain',p);u(c,'filter_type',p);f(c,'filter_gain filter_frequency filter_q',p)
    u(c,'input_type');f(c,'dry_level wet_level');u(c,'window_size');b(c,'process_lfe sync_dry')
def synth(c):
    b(c,'frequency_mode');f(c,'base_frequency');b(c,'operation_mode');f(c,'output_level');b(c,'noise_type');f(c,'noise_level fm_amount');b(c,'oversampling oscillator1_waveform oscillator1_invert');c.s32('oscillator1_transpose');f(c,'oscillator1_level oscillator1_pwm');b(c,'oscillator2_waveform oscillator2_invert');c.s32('oscillator2_transpose');f(c,'oscillator2_level oscillator2_pwm')
SCHEMAS={0x640002:sine,0x650002:silence,0x690003:eq,0x6a0003:delay,0x730003:fdn,0x760003:room,0x7d0003:flanger,0x7e0003:distortion,0x7f0003:convolution,0x810003:meter,0x870003:stereo_delay,0x8b0003:gain,0x8a0003:harmonizer,0x940002:synth}
def decode_plugin(pid,data):
    c=Codec(data=data)
    try:
        SCHEMAS[pid](c);c.finish()
        return {'complete':True,'semantic_complete':not any('uninterpreted' in x['name'] for x in c.fields),'fields':c.fields,'values':c.values,'consumed':c.pos}
    except Exception as e:
        return {'complete':False,'fields':c.fields,'values':c.values,'consumed':c.pos,'tail_hex':data[c.pos:].hex(),'error':str(e),'raw_hex':data.hex()}
def encode_plugin(pid,values):
    c=Codec(values=values);SCHEMAS[pid](c);return c.finish()

# Additional v150 layouts cross-referenced with CUE4Parse, commit
# f2add6564b4b0b0a2e94bec24cdcee25d5281b9c. Values remain in bank units.
def dynamics(c):
    f(c,'threshold ratio attack release output_level'); b(c,'process_lfe channel_link')
def tremolo(c):
    f(c,'mod_depth frequency');u(c,'waveform');f(c,'smooth pwm phase_offset');u(c,'phase_mode');f(c,'phase_spread output_level');b(c,'process_center process_lfe')
def pitch_shift(c):
    u(c,'input_type');f(c,'dry_level wet_level delay_time');b(c,'process_lfe sync_dry');f(c,'pitch_cents');u(c,'filter_type');f(c,'filter_gain filter_frequency filter_q')
def mcdsp_limiter(c):
    f(c,'ceiling threshold knee release');u(c,'character_mode')
def futzbox(c):
    b(c,'enabled','filters.');u(c,'lpf_slope','filters.');f(c,'lpf_frequency lpf_q','filters.');u(c,'hpf_slope','filters.');f(c,'hpf_frequency hpf_q','filters.')
    b(c,'enabled','distortion.');u(c,'mode','distortion.');f(c,'amount intensity rectify','distortion.');u(c,'intensity_mode','distortion.');f(c,'wobble chop_amount','distortion.');u(c,'chop_mode','distortion.')
    b(c,'enabled','eq.');u(c,'filter_type','eq.');f(c,'frequency q gain','eq.')
    b(c,'enabled','noise.');f(c,'level lpf_frequency hpf_frequency threshold range recovery','noise.')
    b(c,'enabled','sim.');u(c,'type','sim.');f(c,'tuning','sim.')
    b(c,'enabled','gate.');f(c,'threshold range attack hold release','gate.')
    b(c,'enabled','lofi.');u(c,'bit_depth downsample_index','lofi.');f(c,'filter','lofi.')
    f(c,'input_gain output_gain balance','global.');c.s32('version')
def iz_multiband(c):
    for i in range(3):
        for j in range(2):
            p=f'band[{i}].distortion[{j}].';f(c,'input_gain overdrive trash mix output_gain',p);u(c,'type',p)
    f(c,'crossover1 crossover2')
def system_sink(c):
    b(c,'allow_3d_audio');u(c,'headphone_configuration speaker_configuration');b(c,'allow_system_audio_objects');c.u16('min_system_audio_objects')
def mastering(c):
    c.array('module_bypass','u8',4);u(c,'band_count','eq.');c.array('eq.band_bypass','u8',6)
    for i in range(6):
        p=f'eq.band[{i}].';u(c,'filter_mode',p);f(c,'frequency gain resonance',p)
    u(c,'band_count link_mode','compressor.');f(c,'link_strength','compressor.');b(c,'link_stereo_pairs','compressor.');c.array('compressor.band_bypass','u8',4);c.array('compressor.crossover','f32',3)
    for i in range(4):f(c,'threshold ratio attack release makeup_gain knee',f'compressor.band[{i}].')
    c.array('master_volume','f32',12);u(c,'mode','limiter.');f(c,'threshold attack release output_gain','limiter.');b(c,'link_mode','limiter.')
def reflect(c):
    f(c,'speed_of_sound center_percent max_reflections dry_gain wet_gain_db max_distance base_texture_frequency');u(c,'fade_out_frames');f(c,'parameter_filter_cutoff');u(c,'parameter_filter_type');f(c,'pitch_threshold distance_threshold');u(c,'threshold_mode');f(c,'distance_warping diffraction_warping');u(c,'output_channel_configuration')
    f(c,'fusing_time strength','decorrelation.');u(c,'algorithm strength_source max_reflection_order','decorrelation.');b(c,'stereo','decorrelation.');f(c,'window_width','decorrelation.');b(c,'hardware_acceleration','decorrelation.')
    for i in range(c.count('curve_count','u16',6)):
        p=f'curve[{i}].';c.s32(p+'index');n=c.count(p+'point_count','u16',12)
        for j in range(n):f(c,'from to',f'{p}point[{j}].');c.u32(f'{p}point[{j}].interpolation')
def tone(c):
    f(c,'gain start_frequency stop_frequency start_random_min start_random_max');b(c,'frequency_sweep');u(c,'sweep_type');f(c,'stop_random_min stop_random_max');u(c,'generator_type generator_mode');f(c,'fixed_duration attack_duration decay_duration sustain_duration sustain_value release_duration');u(c,'channel_mask')
def convolution_v150(c):
    f(c,'pre_delay front_rear_delay stereo_width input_center_level input_lfe_level input_stereo_width front_level rear_level center_level lfe_level dry_level wet_level');u(c,'algorithm_type');f(c,'input_threshold');c.u8('uninterpreted_flag')
SCHEMAS.update({0x660002:tone,0x6c0003:dynamics,0x6d0003:dynamics,0x830003:tremolo,0x880003:pitch_shift,0x671003:mcdsp_limiter,0x6e1003:futzbox,0x91033:iz_multiband,0xae0007:system_sink,0xba0003:mastering,0xab0003:reflect,0x7f0003:convolution_v150})

# AkMP3Source SDK sample SetParamsBlock reads a single AkUInt32 token.
def mp3(c): c.u32('token')
SCHEMAS[0xc90002]=mp3

# Registered by recovered Init.bnk but no nonempty parameter sample in corpus.
def time_stretch(c):
    u(c,'window_size');f(c,'time_stretch time_stretch_random pitch_shift pitch_shift_random output_gain tolerance');c.s32('stereo_processing')
def resonance(c): b(c,'bypass')
def no_output(c): pass
SCHEMAS.update({0x820003:time_stretch,0x641103:resonance,0xb50007:no_output})
