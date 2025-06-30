n = input("请输入学生数：")
print(n, type(n))
n = int(n)
i = 0
while i < n:
    print("这是第%s名学生" % i)
    name = input("请输入学生姓名：")
    code = input("请输入学生成绩：")
    print(name, code)
    code = int(code)
    if code >= 90:
        print("姓名：%s，成绩：%s，等级：%s" % (name, code, '优秀'))
    elif code >= 80:
        print("姓名：%s，成绩：%s，等级：%s" % (name, code, '良好'))
    elif code >= 60:
        print("姓名：%s，成绩：%s，等级：%s" % (name, code, '及格'))
    else:
        print("姓名：%s，成绩：%s，等级：%s" % (name, code, '不及格'))
    i = i + 1
