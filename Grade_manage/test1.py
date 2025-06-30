"""
属性：
    1、类属性
    2、对象属性
方法：
    1、对象方法
    2、类方法
    3、静态方法
"""

class Person:
    name = 'John'
    __age = 21
    class_n = '人工智能23301'
    __sex = '男'
    address = '烟台'

    def __init__(self, name, age, class_n, sex):
        self.name = name     # 对象属性name
        self.__age = age
        self.class_n = class_n
        self.__sex = sex

    def show(self):
        return self.name, self.__age, self.class_n, self.__sex, self.address

    def modify_age(self, age):
        self.__age = age

    @classmethod
    def print_para(cls):
        return cls.name, cls.__age


p = Person('小明', 20, '人工智能23301', '男')
print(p.print_para())
