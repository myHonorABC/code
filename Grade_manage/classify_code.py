"""
学生单科成绩分类
"""

n = input("请输入学生数量：")       # 输入学生成绩个数
n = int(n)
# 循环输入学生的单科成绩
for i in range(n):
    # 输入学生姓名、单科成绩
    name = input("姓名：")
    subject = input("科目：")
    code = input("成绩：")
    # 将学生单科成绩转换为浮点型数据
    code = float(code)
    # 如果学生单科成绩大于等于90分
    if code >= 90:
        print("姓名：%s，科目：%s，成绩：%.2f，分类：优秀" %(name, subject, code))
    # 如果学生成绩大于等于80分，小于90分
    elif code >= 80:
        print("姓名：%s，科目：%s，成绩：%.2f，分类：良好" % (name, subject, code))
    # 如果学生成绩大于等于60分，小于80分
    elif code >= 60:
        print("姓名：%s，科目：%s，成绩：%.2f，分类：及格" % (name, subject, code))
    # 如果学生成绩小于60分
    else:
        print("姓名：%s，科目：%s，成绩：%.2f，分类：不及格" % (name, subject, code))
