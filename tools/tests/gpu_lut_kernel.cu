// SPDX-License-Identifier: MIT
// Direct kernel runner: independent input/output pitches and output canaries.
#include <cuda_runtime.h>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <vector>
#ifndef LUT_SOURCE
#define LUT_SOURCE "../../libavfilter/vf_lut3d_fp32_cuda.cu"
#endif
#include LUT_SOURCE
#define CK(call) do { cudaError_t e=(call); if(e!=cudaSuccess){fprintf(stderr,"%s\n",cudaGetErrorString(e));exit(2);} } while(0)
template<class T> std::vector<T> load(const char *path){
 std::ifstream f(path,std::ios::binary|std::ios::ate);if(!f)exit(3);
 auto bytes=f.tellg();if(bytes<0||bytes%sizeof(T))exit(3);
 std::vector<T> v(bytes/sizeof(T));f.seekg(0);f.read((char*)v.data(),bytes);if(!f)exit(3);return v;
}
struct Output {
 unsigned short *storage,*data;int w,h,p;
 Output(int W,int H,int P):w(W),h(H),p(P){CK(cudaMalloc(&storage,(size_t)(p*h+256)*2));data=storage+128;CK(cudaMemset(storage,0xa5,(size_t)(p*h+256)*2));}
 std::vector<unsigned short> read(){
  std::vector<unsigned short> padded(p*h+256),v(w*h);CK(cudaMemcpy(padded.data(),storage,padded.size()*2,cudaMemcpyDeviceToHost));
  for(int i=0;i<128;i++)if(padded[i]!=0xa5a5||padded[128+p*h+i]!=0xa5a5)exit(4);
  for(int y=0;y<h;y++)for(int x=0;x<p;x++){
   auto value=padded[128+y*p+x];if(x>=w){if(value!=0xa5a5)exit(4);}else{if(value&63)exit(4);v[y*w+x]=value;}
  }return v;
 }
 ~Output(){cudaFree(storage);}
};
int main(int argc,char **argv){
 if(argc!=14){fprintf(stderr,"input rgb-lut output width height lut-size input422 input-full output-full up down padding force-two\n");return 3;}
 int w=atoi(argv[4]),h=atoi(argv[5]),n=atoi(argv[6]),is422=atoi(argv[7]),infull=atoi(argv[8]),outfull=atoi(argv[9]),up=atoi(argv[10]),down=atoi(argv[11]),pad=atoi(argv[12]),two=atoi(argv[13]);
 int ch=is422?h:h/2,yp=w+2*pad,uvp=w+2*pad+6;
 auto input=load<unsigned short>(argv[1]);auto lut=load<float>(argv[2]);
 if(input.size()!=size_t(w)*(h+ch)||lut.size()!=size_t(n)*n*n*3)return 3;
 for(size_t i=0;i<lut.size();i+=3){float r=lut[i],g=lut[i+1],b=lut[i+2],y=.2126f*r+.7152f*g+.0722f*b;lut[i]=y;lut[i+1]=(b-y)/1.8556f;lut[i+2]=(r-y)/1.5748f;}
 unsigned short *dy,*duv;float *dlut;float2 *temp;
 CK(cudaMalloc(&dy,(size_t)yp*h*2));CK(cudaMalloc(&duv,(size_t)uvp*ch*2));CK(cudaMalloc(&dlut,lut.size()*4));CK(cudaMalloc(&temp,(size_t)w*h*sizeof(float2)));
 CK(cudaMemcpy2D(dy,yp*2,input.data(),w*2,w*2,h,cudaMemcpyHostToDevice));CK(cudaMemcpy2D(duv,uvp*2,input.data()+w*h,w*2,w*2,ch,cudaMemcpyHostToDevice));CK(cudaMemcpy(dlut,lut.data(),lut.size()*4,cudaMemcpyHostToDevice));
 Output y(w,h,w+2*pad+10),uv(w,h/2,w+2*pad+18);dim3 block(32,8),grid((w+31)/32,(h+7)/8),cg((w/2+31)/32,(h/2+7)/8);
#ifdef BASELINE
 if(is422||infull||outfull)return 3;
 if(!up&&!down&&!two)lut_fused<<<grid,block>>>(dy,duv,yp,uvp,y.data,uv.data,y.p,uv.p,w,h,dlut,n,0);
 else{lut_main<<<grid,block>>>(dy,duv,yp,uvp,y.data,y.p,temp,w,h,dlut,n,up);CK(cudaGetLastError());lut_chroma<<<cg,block>>>(temp,uv.data,uv.p,w,h,down);}
#else
 if(!up&&!down&&!two)lut_fused<<<grid,block>>>(dy,duv,yp,uvp,y.data,uv.data,y.p,uv.p,w,h,dlut,n,is422,infull,outfull);
 else{
  if(up)lut_main_cubic<<<grid,block>>>(dy,duv,yp,uvp,y.data,y.p,temp,w,h,dlut,n,is422,infull,outfull);
  else lut_main_bilinear<<<grid,block>>>(dy,duv,yp,uvp,y.data,y.p,temp,w,h,dlut,n,is422,infull,outfull);
  CK(cudaGetLastError());
  if(down)lut_chroma_lanczos<<<cg,block>>>(temp,uv.data,uv.p,w,h,outfull);
  else lut_chroma_original<<<cg,block>>>(temp,uv.data,uv.p,w,h,outfull);
 }
#endif
 CK(cudaGetLastError());CK(cudaDeviceSynchronize());auto a=y.read(),b=uv.read();
 std::ofstream f(argv[3],std::ios::binary);f.write((char*)a.data(),a.size()*2);f.write((char*)b.data(),b.size()*2);
 cudaFree(dy);cudaFree(duv);cudaFree(dlut);cudaFree(temp);return !f;
}
