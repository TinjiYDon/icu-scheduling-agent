"""Two prespecified comparisons with seed cluster uncertainty."""
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from paper_data import *
import numpy as np
def draw():
    plt.rcParams.update({'font.sans-serif':['Microsoft YaHei','DejaVu Sans'],'axes.unicode_minus':False})
    p=read(OUT/'main_summary.json')['all']['comparisons']['risk_face_all']['metrics'];q=read(OUT/'replication_summary.json')['all']['comparisons']['risk_face_all']['metrics']
    fig,axs=plt.subplots(ncols=2,figsize=(12.5,5.3),dpi=155)
    fig.subplots_adjust(left=.10,right=.96,wspace=.36,bottom=.23,top=.71)
    fig.text(.034,.91,'换床和病区匹配有怎样的取舍？',fontsize=20,fontweight='bold',color='#142f41')
    fig.text(.035,.822,'主模型与原风险模型配对比较     ·     40 / 80 床     ·     高和极高负荷等权合并',color='#516874',fontsize=11)
    for j,ax in enumerate(axs):
        ax.set_ylim(-.6,2.6)
        ax.set_yticks([2,1,0],['全体','当前高分','当前低分'])
        ax.set_xlim((-6,12) if j==0 else (-1.3,1.1))
        ax.set_xticks([-5,0,5,10] if j==0 else [-1,-.5,0,.5,1])
        ax.tick_params(length=0,pad=8,labelcolor='#334956')
        ax.spines[:].set_visible(False)
        ax.grid(axis='x',color='#ebeff2',linewidth=1)
        ax.axvline(0,color='#899ca4',lw=1.2)
        ax.axvline(5 if not j else -.5,color='#b26b27',lw=1.4,ls='--')
        ax.set_title(['换床率相对降幅（%）','病区匹配率变化（百分点）'][j],loc='left',fontsize=12,pad=14,fontweight='bold',color='#17394d')
        for u,src,color in [(.15,p,'#007d78'),(-.15,q,'#3e5aa3')]:
            for n,key in enumerate([['moves_per_100_patient_days','current_high_move_rate','current_lower_move_rate'],['matching_rate','current_high_matching_rate','current_lower_matching_rate']][j]):
                d=src[key];v=np.array([d[k] for k in ('lower','estimate','upper')])
                l,e,h=(1-v[::-1])*100 if not j else v*100
                y=2-n+u
                ax.plot([l,h],[y,y],color=color,lw=2.3,solid_capstyle='round')
                ax.scatter([e],[y],color=color,s=40,edgecolor='white',lw=.7,zorder=5)
                ax.text(h+(.2 if not j else .04),y,f'{e:+.2f}',va='center',ha='left',color=color,fontsize=9,bbox={'facecolor':'white','edgecolor':'none','pad':0.65})
    for x,t,col in [(.04,'C16 主检验 · 48 个种子','#007d78'),(.285,'C17 复核 · 24 个种子','#3e5aa3')]:
        fig.text(x,.103,'●  '+t,color=col,fontsize=10)
    fig.text(.54,.103,'横线为 95% 配对区间，两个图中均为越右越好。',color='#485d6c',fontsize=10)
    fig.text(.04,.032,'虚线分别标出 5% 换床降幅与 −0.5 个百分点匹配容忍界。分组结果用于分析取舍。病例来自 MIMIC-IV，申请和排床为模拟。',fontsize=9,color='#5b707e')
    fig.savefig(OUT/'primary.png',facecolor='white')
    plt.close(fig)
if __name__=='__main__':draw()
