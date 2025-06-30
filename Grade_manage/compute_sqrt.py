'''
这是一个计算平方根的程序
'''

import math

# input 输入字符串
s = input("输入一个数：")
s = float(s)

if s >= 0:                  # 判断 s
    s = math.sqrt(s)
    print("平方根是：", s)
else:
    print("负数不能开平方：")
print("The End")