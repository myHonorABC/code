'''   学生成绩计算    '''
# 输入学生姓名与各科成绩
name = input("姓名：")
math = input("数学成绩：")
chinese = input("语文成绩：")
english = input("英语成绩：")

math = float(math)
chinese = float(chinese)
english = float(english)

grade_sum = math + chinese + english
average = grade_sum / 3

print("姓名：%s, 总分：%.2f, 平均分：%.2f" %(name, grade_sum, average))
