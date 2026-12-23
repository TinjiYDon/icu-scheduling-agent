"""Regenerate the public training curves from aggregate records."""
import json
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator
from paper_adp import OUT


def load(name):
    return json.loads((OUT/name).read_bytes())


def main():
    plt.rcParams.update({'font.sans-serif':['Microsoft YaHei','SimHei','DejaVu Sans'],
                         'axes.unicode_minus':False, 'font.size':10, 'text.color':'#172f45',
                         'axes.labelcolor':'#365068','xtick.color':'#45627a','ytick.color':'#45627a'})
    a=load('small_other_scales.json')+[load('small.json')['cases'][0]]
    b=load('original_other_scales.json')+[load('original_curve.json')]
    c=load('icu_curve.json')['curve']
    fig,axes=plt.subplots(2,2,figsize=(12,7.6))
    fig.subplots_adjust(top=.79,bottom=.11,left=.075,right=.97,wspace=.20,hspace=.57)
    fig.text(.05,.935,'平均成本近似策略迭代的训练记录',fontsize=19,weight='bold')
    fig.text(.05,.882,'上排按每批状态数分组，曲线为各轮模拟均值。下排仅用历史开发池，每轮更换 16 个场景。',fontsize=11)
    for axis,items,key,title in zip(axes[0],[a,b],['E','mean_cost'],
                                  ['A   两床算例，假设到达率为 0.2 和 0.3','B   214 床算例']):
        assert sorted(x['M'] for x in items)==[1000,10000,100000,1000000]
        for item,color,label in zip(sorted(items,key=lambda z:z['M']),
                                    ['#c5a35a','#d0664f','#269594','#19395c'],['1 千','1 万','10 万','100 万']):
            axis.plot([x[key] for x in item['curve']],color=color,label=label,linewidth=1.65)
        axis.set_title(title,loc='left',fontsize=12,pad=10)
        axis.set_ylabel('日均成本')
        axis.set_xlim(0,len(items[0]['curve'])-1)
    fig.legend(*axes[0,0].get_legend_handles_labels(),loc='upper right',bbox_to_anchor=(.98,.982),
               ncol=4,frameon=False,columnspacing=1.3)
    for axis,k,title,color,y in zip(axes[1],['mean_cost','pct_positive_cap'],
                                   ['C   ICU 每两小时平均成本','D   ICU 选择非零转床额度的比例'],
                                   ['#19395c','#12817e'],['每期成本','占当批决策的百分比']):
        axis.plot([x['evaluation'][k] for x in c],marker='o',ms=3.7,lw=1.65,color=color)
        axis.set_xlim(0,20)
        axis.set_title(title,loc='left',fontsize=12,pad=10)
        axis.set_ylabel(y)
    axes[1,1].set_ylim(bottom=0)
    for ax in axes.ravel():
        ax.set_xlabel('更新轮次')
        ax.xaxis.set_major_locator(MaxNLocator(integer=True,nbins=7))
        ax.spines[['top','right','left']].set_visible(False)
        ax.spines['bottom'].set_color('#bed0dd')
        ax.tick_params(length=0,pad=5)
        ax.grid(axis='y',color='#e0e9ef',lw=.8)
        ax.set_axisbelow(True)
    fig.savefig(OUT/'curves.png',dpi=130)


if __name__=='__main__':
    main()
