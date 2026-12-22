TOOLS = enc_recon_frame_test enum_options qt-faststart scale_slice_test trasher uncoded_frame
TOOLS-$(CONFIG_LIBMYSOFA) += sofa2wavs
TOOLS-$(CONFIG_ZLIB) += cws2fws

tools/target_dec_%_fuzzer.o: tools/target_dec_fuzzer.c | $(MSCL)
	$(COMPILE_C) -DFFMPEG_DECODER=$*

tools/target_enc_%_fuzzer.o: tools/target_enc_fuzzer.c | $(MSCL)
	$(COMPILE_C) -DFFMPEG_ENCODER=$*

tools/target_bsf_%_fuzzer.o: tools/target_bsf_fuzzer.c | $(MSCL)
	$(COMPILE_C) -DFFMPEG_BSF=$*

tools/target_dem_%_fuzzer.o: tools/target_dem_fuzzer.c | $(MSCL)
	$(COMPILE_C) -DFFMPEG_DEMUXER=$* -DIO_FLAT=0

tools/target_dem_fuzzer.o: tools/target_dem_fuzzer.c | $(MSCL)
	$(COMPILE_C) -DIO_FLAT=1

tools/target_io_dem_fuzzer.o: tools/target_dem_fuzzer.c | $(MSCL)
	$(COMPILE_C) -DIO_FLAT=0

tools/target_sws_fuzzer.o: tools/target_sws_fuzzer.c | $(MSCL)
	$(COMPILE_C)

tools/target_swr_fuzzer.o: tools/target_swr_fuzzer.c | $(MSCL)
	$(COMPILE_C)

tools/enc_recon_frame_test$(EXESUF): tools/decode_simple.o
tools/venc_data_dump$(EXESUF): tools/decode_simple.o
tools/scale_slice_test$(EXESUF): tools/decode_simple.o

tools/decode_simple.o: | tools

# The RPU comparator uses internal symbols. Build it only on explicit request,
# always against the exact static libraries (also in builds with both flavors).
tools/dovi_validation/compare$(EXESUF): tools/dovi_validation/compare.o libavcodec/libavcodec.a libavutil/libavutil.a
	$(call LINK,$(LDFLAGS) $(LDEXEFLAGS) $(LD_O) $^ $(EXTRALIBS-avcodec) $(EXTRALIBS-avutil) $(EXTRALIBS))

tools/dovi_validation/compare.o: | tools/dovi_validation
-include $(wildcard tools/dovi_validation/compare.d)
OUTDIRS += tools tools/dovi_validation

clean::
	$(RM) $(CLEANSUFFIXES:%=tools/%) $(CLEANSUFFIXES:%=tools/dovi_validation/%) tools/dovi_validation/compare$(EXESUF)

-include $(wildcard tools/*.d)
