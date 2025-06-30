a = input("请输入第一个字符串：")
b = input("请输入第二个字符串：")

m = len(a)
n = len(b)
flag = 0
if m < n:
    k = m
else:
    k = n
for i in range(k):
    if a[i] > b[i]:
        print("a > b")
        flag = 1
        break
    elif a[i] < b[i]:
        print("a < b")
        flag = 1
        break
if flag == 0:
    if m == n:
        print("a == b")
    elif m > n:
        print("a > b")
    else:
        print("a < b")
