"""
功能：管理学生成绩系统菜单

菜单：
主菜单：1、学生管理；2、成绩管理；3、数据分析与可视化；4、退出
学生管理菜单：1、查询学生信息；2、新增学生信息；3、删除学生信息；4、退出
成绩管理菜单：1、查询学生成绩；2、新增学生成绩；3、删除学生成绩；4、退出
数据分析与可视化菜单：1、计算总分；2、计算平均分；3、单科成绩分类；4、退出

逻辑：
主菜单->1->学生管理菜单
主菜单->2->成绩管理菜单
主菜单->3->数据分析与可视化菜单
学生管理菜单->4->主菜单
成绩管理菜单->4->主菜单
数据分析与可视化菜单->4->主菜单
主菜单->4->退出程序
"""


import student_manager as stum
from project import code_manager as codm
from data_analyse import DataAnalyse
from file_handle import handle_file

menu = {
    'main_menu': [
        '1、学生管理',
        '2、成绩管理',
        '3、数据分析与可视化',
        '4、退出'
    ],
    'student_menu': [
        '1、查询学生信息',
        '2、新增学生信息',
        '3、删除学生信息',
        '4、退出'
    ],
    'code_menu': [
        '1、查询学生成绩',
        '2、新增学生成绩',
        '3、删除学生成绩',
        '4、退出'
    ],
    'data_analyse': [
        '1、计算总分',
        '2、计算平均分',
        '3、单科成绩分类',
        '4、退出'
    ]
}

while True:
    print("Welcome to student performance manager")
    for i in menu['main_menu']:
        print(i)
    choice = input("请选择：")
    if choice == '1':
        while True:
            print("Welcome to student manager!")
            for j in menu['student_menu']:
                print(j)
            choice_student = input("请选择：")
            if choice_student == '1':
                no = input('请输入学号：')
                no = int(no)
                result = stum.find_student(no)
                if result:
                    print(result)
                else:
                    print('未找到该学生信息')
            elif choice_student == '2':
                result = handle_file('student_info.txt')
                for item in result:
                    no = item['no']
                    name = item['name']
                    class_n = item['class']
                    stu_info = {'no': no, 'name': name, 'class': class_n}
                    stum.add_student(stu_info)
                    print(stum.STU_INFO)
            elif choice_student == '3':
                no = int(input('请输入学生学号：'))
                stum.delete_student(no)
                print(stum.STU_INFO)
            else:
                break
    elif choice == '2':
        while True:
            print("Welcome to code manager!")
            for j in menu['code_menu']:
                print(j)
            choice_code = input("请选择：")
            if choice_code == '1':
                # 调用成绩查询函数 find_code(no)
                no = int(input('请输入学号：'))
                code = codm.find_code(no)
                if code:
                    print(code)
                else:
                    print('未找到该学生成绩信息！')
            elif choice_code == '2':
                # 调用学生成绩新增函数 add_code(code_info)
                no = int(input('请输入学生学号：'))
                chinese = float(input('请输入语文成绩：'))
                math = float(input('请输入数学成绩：'))
                english = float(input('请输入英语成绩：'))
                code_info = {'no': no, 'chinese': chinese, 'math': math, 'english': english}
                codm.add_code(code_info)
            elif choice_code == '3':
                # 调用学生成绩删除函数 delete_code(no)
                no = int(input('请输入学生学号：'))
                codm.delete_code(no)
            else:
                break
    elif choice == '3':
        while True:
            print("Welcome to data analyse!")
            for j in menu['data_analyse']:
                print(j)
            choice_data = input("请选择：")
            if choice_data == '4':
                break
            no = int(input("请输入学生学号："))
            # class_n = input('请输入学生班级：')
            # year = int(input('请输入学年：'))
            p = DataAnalyse(no, '人工智能23301', 2023)
            if choice_data == '1':
                p.compute_total()
            elif choice_data == '2':
                p.compute_average()
            elif choice_data == '3':
                subject = input("请输入需要分类的科目（chinese,math,english三选一）：")
                p.classify_code(subject)
            else:
                break
    else:
        break
