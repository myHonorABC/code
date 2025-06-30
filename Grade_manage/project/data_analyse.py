"""
功能：数据分析与可视化类，用于计算学生成绩总分、平均分，对学生单科成绩进行分类。
"""
from code_manager import find_code


class DataAnalyse:
    """
    数据分析与可视化类
    对象属性：
        no：学生学号
        class_n：班级
        year：学年
    对象方法：
        compute_total：计算学生成绩总分
        compute_average：计算学生成绩平均分
        classify_code：对学生单科成绩进行分类
    """
    def __init__(self, no, class_n, year):
        self.no = no
        self.class_n = class_n
        self.year = year
        self.subject_number = 3

    def compute_total(self):
        code_info = find_code(self.no)
        if code_info:
            total = code_info['chinese'] + code_info['math'] + code_info['english']
            print('学号是 %s 的学生的总成绩为：%s' % (self.no, total))
            return total
        return False

    def compute_average(self):
        result = self.compute_total()
        if result:
            average = result / self.subject_number
            print('学号是 %s 的学生的平均成绩为：%s' % (self.no, average))
            return average
        return False

    def classify_code(self, subject):
        code_info = find_code(self.no)
        if code_info:
            code_sub = code_info[subject]
            if code_sub >= 90:
                print("学号：%s，科目：%s，成绩：%.2f，分类：优秀" % (self.no, subject, code_sub))
            elif code_sub >= 80:
                print("学号：%s，科目：%s，成绩：%.2f，分类：良好" % (self.no, subject, code_sub))
            elif code_sub >= 60:
                print("学号：%s，科目：%s，成绩：%.2f，分类：及格" % (self.no, subject, code_sub))
            else:
                print("学号：%s，科目：%s，成绩：%.2f，分类：不及格" % (self.no, subject, code_sub))
        return False
