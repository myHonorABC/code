import numpy

"""
数据分析与处理：numpy, pandas, matplotlib, 
机器学习：sklearn, 
深度学习：tensorflow, keras
"""

list1 = [1, 1, 2, 3, 3]

list2 = []
for i in list1:
    if i not in list2:
        list2.append(i)     # [1, 2, 3]

list1 = list2
print(list1)


list1 = list(set(list1))      # 列表去重
print(list1)
