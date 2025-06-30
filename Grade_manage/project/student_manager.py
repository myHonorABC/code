"""
功能：管理学生信息，定义三个函数，分别为：
1、查询学生信息函数；
2、新增学生信息函数；
3、删除学生信息函数。

学生信息包含：
1、学号
2、姓名
3、年级

function:
1、find_student(no)：
    遍历学生信息列表是否包含该学生学号，return学生信息
2、add_student(stu_info)：
    遍历学生信息列表是否包含需要添加的学生学号，如果包含给提示：已录入该学生信息！；如果不包含，直接添加。
3、delete_student(no)：
    遍历学生信息列表是否包含需要删除的学生学号，如果不包含给提示：未找到该学生，无法删除；如果包含直接删除，需要调用成绩信息删除函数。
"""

# from code_manager import delete_code

from static_variable import STU_INFO
from static_variable import CODE_INFO


def find_student(no):
    """
    功能：查找学生信息
    :param no: 学生学号
    :return: 如果未空或者未查找到学生信息返回 False，其他的返回学生信息
    """
    if not STU_INFO:
        print('学生信息列表为空！')
        return False
    for i in STU_INFO:
        if i['no'] == no:
            return i
    return False


def add_student(stu_info):
    """
    功能：添加学生信息
    :param stu_info:学生信息
    :return:
    """
    temp = find_student(stu_info['no'])
    if temp:
        print('你已添加过该学生信息！')
    else:
        STU_INFO.append(stu_info)


def delete_student(no):
    """
    功能：删除学生信息
    :param no: 学号
    :return:
    """
    temp = find_student(no)
    if temp:
        # 删除学生信息
        number = STU_INFO.index(temp)
        del STU_INFO[number]
        code_temp = False
        for i in CODE_INFO:
            if i['no'] == no:
                code_temp = i
                break
        if code_temp:
            number = CODE_INFO.index(code_temp)
            del CODE_INFO[number]
        else:
            print('未找到该学生的成绩信息！')
        # delete_code(no)
        # 补全代码：删除学生信息的同时，删除学生成绩信息
    else:
        # 提示未找到学生信息
        print('未找到该学生信息，无法删除！')
