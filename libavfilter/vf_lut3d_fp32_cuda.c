// SPDX-License-Identifier: MIT
/* P010/P210 BT.709 matrix / left chroma FP32 LUT filter. */
#include <stdio.h>
#include <math.h>
#include <string.h>
#include "libavutil/hwcontext.h"
#include "libavutil/mem.h"
#include "libavutil/time.h"
#include "libavutil/opt.h"
#include "libavutil/cuda_check.h"
#include "libavutil/hwcontext_cuda_internal.h"
#include "avfilter.h"
#include "filters.h"
#include "cuda/load_helper.h"
#define MAX_PENDING 8
typedef struct PendingFrame {
 AVFrame *input, *output;
 CUevent done;
} PendingFrame;
typedef struct LutContext {
 const AVClass *class; char *file; int n; float *host; int profile; int async, depth; int chroma_up, chroma_down;
 int input_422, out_range;
 PendingFrame pending[MAX_PENDING];
 int head, count, high_water; unsigned waits;
 AVCUDADeviceContext *hw; AVBufferRef *frames;
 CUmodule module; CUfunction main, chroma, fused; CUdeviceptr lut, temp;
} LutContext;
#define CU(call) FF_CUDA_CHECK_DL(ctx,s->hw->internal->cuda_dl,call)
static int init(AVFilterContext *ctx){
 LutContext *s=ctx->priv;FILE *f;char line[1024];int count=0,ret=AVERROR(EINVAL),seen=0;
 if(!s->file || !(f=fopen(s->file,"r")))return AVERROR(EINVAL);
 while(fgets(line,sizeof(line),f)){
  char *p=line;float a,b,c;int n;while(*p==' '||*p=='\t')p++;
  if(*p=='#'||*p=='\n'||*p=='\r'||!*p)continue;
  if(!strncmp(p,"TITLE",5))continue;
  if(sscanf(p,"LUT_3D_SIZE %d",&n)==1){if(seen||n<2||n>129)goto end;s->n=n;seen=1;s->host=av_malloc_array((size_t)n*n*n*3,sizeof(float));if(!s->host){ret=AVERROR(ENOMEM);goto end;}continue;}
  if(!strncmp(p,"DOMAIN_MIN",10)){if(sscanf(p+10,"%f %f %f",&a,&b,&c)!=3||a!=0||b!=0||c!=0)goto end;continue;}
  if(!strncmp(p,"DOMAIN_MAX",10)){if(sscanf(p+10,"%f %f %f",&a,&b,&c)!=3||a!=1||b!=1||c!=1)goto end;continue;}
  if(!s->host||sscanf(p,"%f %f %f",&a,&b,&c)!=3||!isfinite(a)||!isfinite(b)||!isfinite(c)||count>=s->n*s->n*s->n)goto end;
  s->host[3*count]=a;s->host[3*count+1]=b;s->host[3*count+2]=c;count++;
 }
 if(!ferror(f)&&seen&&count==s->n*s->n*s->n){
  /* Linear output matrix commutes with tetrahedral interpolation.
   * Keep floating-point headroom; clamp/quantize only at P010 output. */
  for(int i=0;i<count;i++){
   float r=s->host[3*i],g=s->host[3*i+1],b=s->host[3*i+2];
   float y=.2126f*r+.7152f*g+.0722f*b;
   s->host[3*i]=y;s->host[3*i+1]=(b-y)/1.8556f;s->host[3*i+2]=(r-y)/1.5748f;
  }
  ret=0;
 }
end: fclose(f);if(ret<0)av_log(ctx,AV_LOG_ERROR,"Invalid cube; require finite 3D LUT, domain [0,1], size 2..129\n");return ret;
}
static int config(AVFilterLink *out){
 AVFilterContext *ctx=out->src;LutContext *s=ctx->priv;AVFilterLink *in=ctx->inputs[0];AVHWFramesContext *fc,*oc;CudaFunctions *cu;CUcontext dummy;int ret;
 extern const unsigned char ff_vf_lut3d_fp32_cuda_ptx_data[];
 extern const unsigned int ff_vf_lut3d_fp32_cuda_ptx_len;
 if(!ff_filter_link(in)->hw_frames_ctx)return AVERROR(EINVAL);
 fc=(AVHWFramesContext*)ff_filter_link(in)->hw_frames_ctx->data;
 if((fc->sw_format!=AV_PIX_FMT_P010LE&&fc->sw_format!=AV_PIX_FMT_P210LE)||(in->w&1)||(in->h&1)){
  av_log(ctx,AV_LOG_ERROR,"Require CUDA P010/P210 input with even width and height\n");return AVERROR(EINVAL);
 }
 s->input_422=fc->sw_format==AV_PIX_FMT_P210LE;
 av_log(ctx,AV_LOG_VERBOSE,"CUDA LUT input=%s output=p010le size=%dx%d\n",s->input_422?"p210le":"p010le",in->w,in->h);
 s->hw=fc->device_ctx->hwctx;cu=s->hw->internal->cuda_dl;
 s->frames=av_hwframe_ctx_alloc(fc->device_ref);if(!s->frames)return AVERROR(ENOMEM);
 oc=(AVHWFramesContext*)s->frames->data;oc->format=AV_PIX_FMT_CUDA;oc->sw_format=AV_PIX_FMT_P010LE;oc->width=in->w;oc->height=in->h;
 if((ret=av_hwframe_ctx_init(s->frames))<0)return ret;
 out->w=in->w;out->h=in->h;out->sample_aspect_ratio=in->sample_aspect_ratio;
 ff_filter_link(out)->hw_frames_ctx=av_buffer_ref(s->frames);if(!ff_filter_link(out)->hw_frames_ctx)return AVERROR(ENOMEM);
 if((ret=CU(cu->cuCtxPushCurrent(s->hw->cuda_ctx)))<0)return ret;
#define TRY(x) do{ret=(x);if(ret<0)goto done;}while(0)
 TRY(ff_cuda_load_module(ctx,s->hw,&s->module,ff_vf_lut3d_fp32_cuda_ptx_data,ff_vf_lut3d_fp32_cuda_ptx_len));
 TRY(CU(cu->cuModuleGetFunction(&s->main,s->module,s->chroma_up?"lut_main_cubic":"lut_main_bilinear")));
 TRY(CU(cu->cuModuleGetFunction(&s->chroma,s->module,s->chroma_down?"lut_chroma_lanczos":"lut_chroma_original")));
 TRY(CU(cu->cuModuleGetFunction(&s->fused,s->module,"lut_fused")));
 TRY(CU(cu->cuMemAlloc(&s->lut,(size_t)s->n*s->n*s->n*3*sizeof(float))));
 TRY(CU(cu->cuMemcpyHtoD(s->lut,s->host,(size_t)s->n*s->n*s->n*3*sizeof(float))));
 if(s->chroma_up || s->chroma_down)
  TRY(CU(cu->cuMemAlloc(&s->temp,(size_t)in->w*in->h*2*sizeof(float))));
 if(s->async)for(int i=0;i<s->depth;i++)
  TRY(CU(cu->cuEventCreate(&s->pending[i].done,CU_EVENT_DISABLE_TIMING)));
done: CU(cu->cuCtxPopCurrent(&dummy));return ret;
}
/* All pending events and both frame references belong to this filter.
 * Kernels, shared scratch reuse and downstream NVENC run on the same stream.
 * A completed event covers both kernels, without waiting for later NVENC work.
 * Keep output too: a null sink may drop it before GPU writes have completed.
 * Called only while the CUDA context is current. */
static int reap(AVFilterContext *ctx){
 LutContext *s=ctx->priv;CudaFunctions *cu=s->hw->internal->cuda_dl;
 while(s->count){
  PendingFrame *p=&s->pending[s->head];
  CUresult result=cu->cuEventQuery(p->done);int ret;
  if(result==CUDA_ERROR_NOT_READY){
   if(s->count<s->depth)break;
   s->waits++;result=cu->cuEventSynchronize(p->done);
  }
  if((ret=CU(result))<0)return ret;
  av_frame_free(&p->input);av_frame_free(&p->output);
  s->head=(s->head+1)%s->depth;s->count--;
 }
 return 0;
}
static int frame(AVFilterLink *link,AVFrame *in){
 AVFilterContext *ctx=link->dst;LutContext *s=ctx->priv;CudaFunctions *cu=s->hw->internal->cuda_dl;AVFrame *out=NULL;CUcontext dummy;int ret,w=in->width,h=in->height;
 int yp=in->linesize[0]/2,up=in->linesize[1]/2,op,cp,input_full,output_full;
 AVFrame *keep=NULL;
 int64_t t0=0,t1=0,t2=0,t3=0,t4=0,t5=0;
 if(s->profile)t0=av_gettime_relative();
 if(in->colorspace!=AVCOL_SPC_BT709||(in->color_range!=AVCOL_RANGE_MPEG&&in->color_range!=AVCOL_RANGE_JPEG)||in->chroma_location!=AVCHROMA_LOC_LEFT){av_log(ctx,AV_LOG_ERROR,"Require explicit BT709 matrix, limited/full range and left chroma metadata\n");ret=AVERROR(EINVAL);goto fail;}
 input_full=in->color_range==AVCOL_RANGE_JPEG;
 output_full=s->out_range==AVCOL_RANGE_UNSPECIFIED?input_full:s->out_range==AVCOL_RANGE_JPEG;
 out=av_frame_alloc();if(!out){ret=AVERROR(ENOMEM);goto fail;}
 if((ret=av_hwframe_get_buffer(s->frames,out,0))<0)goto fail;
 if((ret=av_frame_copy_props(out,in))<0)goto fail;
 /* As for the software lut3d filter, scene metadata describes the pixels
  * before the transform. Never attach the old Dolby RPU to graded output. */
 av_frame_side_data_remove_by_props(&out->side_data, &out->nb_side_data,
                                    AV_SIDE_DATA_PROP_COLOR_DEPENDENT);
 out->color_range=output_full?AVCOL_RANGE_JPEG:AVCOL_RANGE_MPEG;
 out->chroma_location=AVCHROMA_LOC_LEFT;
 if(s->async){keep=av_frame_clone(out);if(!keep){ret=AVERROR(ENOMEM);goto fail;}}
 op=out->linesize[0]/2;cp=out->linesize[1]/2;
 if(s->profile)t1=av_gettime_relative();
 if((ret=CU(cu->cuCtxPushCurrent(s->hw->cuda_ctx)))<0)goto fail;
 if(s->async&&(ret=reap(ctx))<0)goto pop_fail;
 if(s->profile)t2=av_gettime_relative();
 if(!s->chroma_up&&!s->chroma_down){
  void *args[]={&in->data[0],&in->data[1],&yp,&up,&out->data[0],&out->data[1],&op,&cp,&w,&h,&s->lut,&s->n,&s->input_422,&input_full,&output_full};
  ret=CU(cu->cuLaunchKernel(s->fused,(w+31)/32,(h+7)/8,1,32,8,1,0,s->hw->stream,args,NULL));
 }else{
 {void *args[]={&in->data[0],&in->data[1],&yp,&up,&out->data[0],&op,&s->temp,&w,&h,&s->lut,&s->n,&s->input_422,&input_full,&output_full};
 ret=CU(cu->cuLaunchKernel(s->main,(w+31)/32,(h+7)/8,1,32,8,1,0,s->hw->stream,args,NULL));}
 if(ret>=0){void *args[]={&s->temp,&out->data[1],&cp,&w,&h,&output_full};ret=CU(cu->cuLaunchKernel(s->chroma,(w/2+31)/32,(h/2+7)/8,1,32,8,1,0,s->hw->stream,args,NULL));}
 }
 if(s->profile)t3=av_gettime_relative();
 if(s->async&&ret>=0){
  PendingFrame *p=&s->pending[(s->head+s->count)%s->depth];
  ret=CU(cu->cuEventRecord(p->done,s->hw->stream));
  if(ret>=0){
   p->input=in;in=NULL;p->output=keep;keep=NULL;s->count++;
   if(s->count>s->high_water)s->high_water=s->count;
  }
 }
 /* A partial launch or failed event record must not release live surfaces. */
 if(!s->async||ret<0){int sync=CU(cu->cuStreamSynchronize(s->hw->stream));if(ret>=0)ret=sync;}
 if(s->profile)t4=av_gettime_relative();
 CU(cu->cuCtxPopCurrent(&dummy));if(ret<0)goto fail;
 av_frame_free(&in);
 if(s->profile){
  t5=av_gettime_relative();
  av_log(ctx,AV_LOG_INFO,"host_profile alloc_us=%lld context_us=%lld launch_us=%lld sync_us=%lld release_us=%lld total_us=%lld\n",
         (long long)(t1-t0),(long long)(t2-t1),(long long)(t3-t2),(long long)(t4-t3),(long long)(t5-t4),(long long)(t5-t0));
 }
 return ff_filter_frame(ctx->outputs[0],out);
pop_fail: CU(cu->cuCtxPopCurrent(&dummy));
fail:av_frame_free(&in);av_frame_free(&out);av_frame_free(&keep);return ret;
}
static void uninit(AVFilterContext *ctx){
 LutContext *s=ctx->priv;if(s->hw){CudaFunctions *cu=s->hw->internal->cuda_dl;CUcontext dummy;if(CU(cu->cuCtxPushCurrent(s->hw->cuda_ctx))>=0){cu->cuStreamSynchronize(s->hw->stream);
 for(int i=0;i<MAX_PENDING;i++){
  av_frame_free(&s->pending[i].input);av_frame_free(&s->pending[i].output);
  if(s->pending[i].done)cu->cuEventDestroy(s->pending[i].done);
 }
 if(s->async)av_log(ctx,AV_LOG_INFO,"async_queue high_water=%d capacity=%d waits=%u\n",s->high_water,s->depth,s->waits);
 if(s->temp)cu->cuMemFree(s->temp);if(s->lut)cu->cuMemFree(s->lut);if(s->module)cu->cuModuleUnload(s->module);CU(cu->cuCtxPopCurrent(&dummy));}}
 av_buffer_unref(&s->frames);av_freep(&s->host);
}
static const AVOption options[]={ {"file","Cube LUT with unit domain",offsetof(LutContext,file),AV_OPT_TYPE_STRING,{.str=NULL},0,0,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM},{"profile","Log host allocation/launch/synchronization time",offsetof(LutContext,profile),AV_OPT_TYPE_BOOL,{.i64=0},0,1,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM},{"async","Retain frames until CUDA events complete",offsetof(LutContext,async),AV_OPT_TYPE_BOOL,{.i64=0},0,1,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM},{"depth","Maximum retained frame pairs",offsetof(LutContext,depth),AV_OPT_TYPE_INT,{.i64=4},1,MAX_PENDING,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM},{"chroma_up","Chroma reconstruction: 0 bilinear, 1 Catmull-Rom",offsetof(LutContext,chroma_up),AV_OPT_TYPE_INT,{.i64=0},0,1,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM},{"chroma_down","Chroma reduction: 0 original, 1 Lanczos2 low-pass",offsetof(LutContext,chroma_down),AV_OPT_TYPE_INT,{.i64=0},0,1,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM},
 {"out_range","Output range (auto follows each input frame)",offsetof(LutContext,out_range),AV_OPT_TYPE_INT,{.i64=AVCOL_RANGE_UNSPECIFIED},AVCOL_RANGE_UNSPECIFIED,AVCOL_RANGE_JPEG,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM,.unit="out_range"},
 {"auto","Follow input range",0,AV_OPT_TYPE_CONST,{.i64=AVCOL_RANGE_UNSPECIFIED},0,0,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM,.unit="out_range"},
 {"limited","Limited output range",0,AV_OPT_TYPE_CONST,{.i64=AVCOL_RANGE_MPEG},0,0,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM,.unit="out_range"},
 {"full","Full output range",0,AV_OPT_TYPE_CONST,{.i64=AVCOL_RANGE_JPEG},0,0,AV_OPT_FLAG_FILTERING_PARAM|AV_OPT_FLAG_VIDEO_PARAM,.unit="out_range"},
 {NULL}};
static const AVClass klass={.class_name="lut3d_fp32_cuda",.item_name=av_default_item_name,.option=options,.version=LIBAVUTIL_VERSION_INT};
static const AVFilterPad inputs[]={{.name="default",.type=AVMEDIA_TYPE_VIDEO,.filter_frame=frame}};
static const AVFilterPad outputs[]={{.name="default",.type=AVMEDIA_TYPE_VIDEO,.config_props=config}};
const FFFilter ff_vf_lut3d_fp32_cuda={.p.name="lut3d_fp32_cuda",.p.description="FP32 tetrahedral LUT on CUDA P010/P210 to P010",.p.priv_class=&klass,.priv_size=sizeof(LutContext),.init=init,.uninit=uninit,FILTER_INPUTS(inputs),FILTER_OUTPUTS(outputs),FILTER_SINGLE_PIXFMT(AV_PIX_FMT_CUDA),.flags_internal=FF_FILTER_FLAG_HWFRAME_AWARE};
