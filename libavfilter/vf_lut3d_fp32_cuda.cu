// SPDX-License-Identifier: MIT
// FP32 LUT and arithmetic; no texture interpolation or fast math.
#include <cuda_runtime.h>
__device__ float clampf(float x,float a,float b){return fminf(b,fmaxf(a,x));}
__device__ float2 uvread2(const unsigned short *uv,int pitch,int w,int h,int x,int y){
 x=max(0,min(w-1,x));y=max(0,min(h-1,y));
 ushort2 v=reinterpret_cast<const ushort2*>(uv+y*pitch)[x];
 return make_float2((v.x>>6)-512.f,(v.y>>6)-512.f);
}
__device__ float2 sampleuv2(const unsigned short *uv,int pitch,int w,int h,int x,int y,int input_422,int input_full){
 float fx=x*.5f,fy=input_422?(float)y:(y-.5f)*.5f;int ix=(int)floorf(fx),iy=(int)floorf(fy);fx-=ix;fy-=iy;
 float2 a=uvread2(uv,pitch,w,h,ix,iy),b=uvread2(uv,pitch,w,h,ix+1,iy);
 // P210 has one chroma row per luma row: reconstruct horizontally only.
 if(input_422)return make_float2((a.x+(b.x-a.x)*fx)/(input_full?1023.f:896.f),
                                (a.y+(b.y-a.y)*fx)/(input_full?1023.f:896.f));
 float2 d=uvread2(uv,pitch,w,h,ix,iy+1),e=uvread2(uv,pitch,w,h,ix+1,iy+1);
 return make_float2(((a.x+(b.x-a.x)*fx)*(1-fy)+(d.x+(e.x-d.x)*fx)*fy)/(input_full?1023.f:896.f),
                    ((a.y+(b.y-a.y)*fx)*(1-fy)+(d.y+(e.y-d.y)*fx)*fy)/(input_full?1023.f:896.f));
}
__device__ float cubic_weight(float t){
 t=fabsf(t);if(t<1.f)return (1.5f*t-2.5f)*t*t+1.f;
 if(t<2.f)return ((-.5f*t+2.5f)*t-4.f)*t+2.f;return 0.f;
}
__device__ float2 cubicuv2(const unsigned short *uv,int pitch,int w,int h,int x,int y,int input_422,int input_full){
 float fx=x*.5f,fy=input_422?(float)y:(y-.5f)*.5f;int ix=(int)floorf(fx),iy=(int)floorf(fy);fx-=ix;fy-=iy;
 float2 sum=make_float2(0,0);
 // At P210's integer vertical coordinate, Catmull-Rom has only one tap.
 for(int j=input_422?0:-1;j<=(input_422?0:2);j++)for(int i=-1;i<=2;i++){
  float a=cubic_weight(i-fx)*cubic_weight(j-fy);float2 v=uvread2(uv,pitch,w,h,ix+i,iy+j);
  sum.x+=a*v.x;sum.y+=a*v.y;
 }
 return make_float2(sum.x/(input_full?1023.f:896.f),sum.y/(input_full?1023.f:896.f));
}
__device__ float3 lut_eval(const float *lut,int n,float3 v){
 float r=clampf(v.x,0,1)*(n-1),g=clampf(v.y,0,1)*(n-1),b=clampf(v.z,0,1)*(n-1);
 int ir=min((int)r,n-2),ig=min((int)g,n-2),ib=min((int)b,n-2);
 float f0=r-ir,f1=g-ig,f2=b-ib;int s0=3,s1=3*n,s2=3*n*n;
 // Same three comparisons as the reference sorting network, without
 // dynamically indexed local arrays for fractions, order or strides.
 if(f0<f1){float f=f0;f0=f1;f1=f;int t=s0;s0=s1;s1=t;}
 if(f0<f2){float f=f0;f0=f2;f2=f;int t=s0;s0=s2;s2=t;}
 if(f1<f2){float f=f1;f1=f2;f2=f;int t=s1;s1=s2;s2=t;}
 int q0=3*(ir+n*(ig+n*ib)),q1=q0+s0,q2=q1+s1,q3=q2+s2;
 float3 out;
 float a=lut[q0],c=lut[q1],d=lut[q2],e=lut[q3];
 out.x=((a+f0*(c-a))+f1*(d-c))+f2*(e-d);
 a=lut[q0+1];c=lut[q1+1];d=lut[q2+1];e=lut[q3+1];
 out.y=((a+f0*(c-a))+f1*(d-c))+f2*(e-d);
 a=lut[q0+2];c=lut[q1+2];d=lut[q2+2];e=lut[q3+2];
 out.z=((a+f0*(c-a))+f1*(d-c))+f2*(e-d);
 return out;
}
__device__ unsigned short quant(float v){return (unsigned short)(__float2int_rn(clampf(v,0,1023))<<6);}
__device__ float3 evaluate_pixel(const unsigned short *y,const unsigned short *uv,int yp,int up,int w,int h,int x,int j,const float *lut,int n,int chroma_up,int input_422,int input_full){
 float Y=input_full?(y[j*yp+x]>>6)/1023.f:((y[j*yp+x]>>6)-64.f)/876.f;
 int ch=input_422?h:h/2;
 float2 UV=chroma_up?cubicuv2(uv,up,w/2,ch,x,j,input_422,input_full):sampleuv2(uv,up,w/2,ch,x,j,input_422,input_full);float U=UV.x,V=UV.y;
 return lut_eval(lut,n,make_float3(Y+1.5748f*V,Y-(.0722f*1.8556f/.7152f)*U-(.2126f*1.5748f/.7152f)*V,Y+1.8556f*U));
}
template<int chroma_up> __device__ void lut_main_impl(const unsigned short *y,const unsigned short *uv,int yp,int up,unsigned short *out,int op,float2 *chroma,int w,int h,const float *lut,int n,int input_422,int input_full,int output_full){
 int x=blockIdx.x*blockDim.x+threadIdx.x,j=blockIdx.y*blockDim.y+threadIdx.y;if(x>=w||j>=h)return;
 // LUT nodes store unquantized YUV; input coordinates remain RGB.
 float3 v=evaluate_pixel(y,uv,yp,up,w,h,x,j,lut,n,chroma_up,input_422,input_full);
 out[j*op+x]=quant(output_full?1023.f*v.x:64.f+876.f*v.x);chroma[j*w+x]=make_float2(v.y,v.z);
}
template<int chroma_down> __device__ void lut_chroma_impl(const float2 *src,unsigned short *out,int pitch,int w,int h,int output_full){
 int x=blockIdx.x*blockDim.x+threadIdx.x,y=blockIdx.y*blockDim.y+threadIdx.y;if(x>=w/2||y>=h/2)return;
 float2 sum=make_float2(0,0);
 if(chroma_down){
  // sinc(t/2)*sinc(t/4), normalized separately at x=0 and y=0.5.
  const float wx[7]={-.03154330896f,0.f,.2838897806f,.4953070567f,.2838897806f,0.f,-.03154330896f};
  const float wy[8]={-.008863332076f,-.04194003395f,.1165000943f,.4343032717f,.4343032717f,.1165000943f,-.04194003395f,-.008863332076f};
  for(int j=0;j<8;j++)for(int i=0;i<7;i++){
   float2 v=src[max(0,min(h-1,2*y+j-3))*w+max(0,min(w-1,2*x+i-3))];
   float a=wx[i]*wy[j];sum.x+=a*v.x;sum.y+=a*v.y;
  }
 }else for(int j=0;j<2;j++)for(int i=-1;i<=1;i++){float a=(i==0?.5f:.25f)*.5f;float2 v=src[(2*y+j)*w+max(0,min(w-1,2*x+i))];sum.x+=a*v.x;sum.y+=a*v.y;}
 out[y*pitch+2*x]=quant(512.f+(output_full?1023.f:896.f)*sum.x);out[y*pitch+2*x+1]=quant(512.f+(output_full?1023.f:896.f)*sum.y);
}
// A 32x8 output tile needs one extra column on the left for the original
// 3x2 chroma filter. Keep this halo and full-resolution UV in shared memory.
extern "C" __global__ void lut_fused(const unsigned short *y,const unsigned short *uv,int yp,int up,unsigned short *out,unsigned short *outuv,int op,int cp,int w,int h,const float *lut,int n,int input_422,int input_full,int output_full){
 __shared__ float2 tile[8][33];
 int tx=threadIdx.x,ty=threadIdx.y,x=blockIdx.x*32+tx,j=blockIdx.y*8+ty;
 // All threads participate in the barrier, including partial edge tiles.
 float3 v=evaluate_pixel(y,uv,yp,up,w,h,min(x,w-1),min(j,h-1),lut,n,0,input_422,input_full);
 tile[ty][tx+1]=make_float2(v.y,v.z);
 if(x<w&&j<h)out[j*op+x]=quant(output_full?1023.f*v.x:64.f+876.f*v.x);
 if(tx==0){v=evaluate_pixel(y,uv,yp,up,w,h,max(0,x-1),min(j,h-1),lut,n,0,input_422,input_full);tile[ty][0]=make_float2(v.y,v.z);}
 __syncthreads();
 if(tx<16&&ty<4){
  int cx=blockIdx.x*16+tx,cy=blockIdx.y*4+ty;
  if(cx<w/2&&cy<h/2){
   float2 sum=make_float2(0,0);
   for(int jj=0;jj<2;jj++)for(int i=-1;i<=1;i++){
    float a=(i==0?.5f:.25f)*.5f;float2 c=tile[2*ty+jj][2*tx+i+1];sum.x+=a*c.x;sum.y+=a*c.y;
   }
   outuv[cy*cp+2*cx]=quant(512.f+(output_full?1023.f:896.f)*sum.x);outuv[cy*cp+2*cx+1]=quant(512.f+(output_full?1023.f:896.f)*sum.y);
  }
 }
}

extern "C" __global__ void lut_main_bilinear(const unsigned short *y,const unsigned short *uv,int yp,int up,unsigned short *out,int op,float2 *chroma,int w,int h,const float *lut,int n,int input_422,int input_full,int output_full){lut_main_impl<0>(y,uv,yp,up,out,op,chroma,w,h,lut,n,input_422,input_full,output_full);}
extern "C" __global__ void lut_main_cubic(const unsigned short *y,const unsigned short *uv,int yp,int up,unsigned short *out,int op,float2 *chroma,int w,int h,const float *lut,int n,int input_422,int input_full,int output_full){lut_main_impl<1>(y,uv,yp,up,out,op,chroma,w,h,lut,n,input_422,input_full,output_full);}
extern "C" __global__ void lut_main(const unsigned short *y,const unsigned short *uv,int yp,int up,unsigned short *out,int op,float2 *chroma,int w,int h,const float *lut,int n,int chroma_up,int input_422,int input_full,int output_full){if(chroma_up)lut_main_impl<1>(y,uv,yp,up,out,op,chroma,w,h,lut,n,input_422,input_full,output_full);else lut_main_impl<0>(y,uv,yp,up,out,op,chroma,w,h,lut,n,input_422,input_full,output_full);}

extern "C" __global__ void lut_chroma_original(const float2 *src,unsigned short *out,int pitch,int w,int h,int output_full){lut_chroma_impl<0>(src,out,pitch,w,h,output_full);}
extern "C" __global__ void lut_chroma_lanczos(const float2 *src,unsigned short *out,int pitch,int w,int h,int output_full){lut_chroma_impl<1>(src,out,pitch,w,h,output_full);}
extern "C" __global__ void lut_chroma(const float2 *src,unsigned short *out,int pitch,int w,int h,int chroma_down,int output_full){if(chroma_down)lut_chroma_impl<1>(src,out,pitch,w,h,output_full);else lut_chroma_impl<0>(src,out,pitch,w,h,output_full);}
